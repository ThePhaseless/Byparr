import asyncio
import json
import time
import warnings
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated
from urllib.parse import urldefrag

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import RedirectResponse
from invisible_playwright.async_api import Error as PlaywrightError
from invisible_playwright.async_api import TimeoutError as PlaywrightTimeoutError
from playwright.async_api import Frame, Response, Route
from pydantic import ValidationError

from src.challenge import challenge_present, solve_challenge
from src.content import build_response_content
from src.models import (
    HealthcheckResponse,
    LinkRequest,
    LinkResponse,
    Solution,
)
from src.utils import (
    BrowserDepClass,
    TimeoutTimer,
    get_browser,
    logger,
    remaining_ms,
)
from src.consts import BROWSER_WS_HOST
from src import ws

warnings.filterwarnings("ignore", category=SyntaxWarning)


router = APIRouter()

# Cloudflare contract: the widget writes its one-time token to this hidden input.
# ponytail: first widget only; pages with several Turnstile widgets need a custom wait_for.
TURNSTILE_WAIT = "() => { const el = document.querySelector('[name=cf-turnstile-response]'); return !el || !!el.value; }"
TURNSTILE_TOKEN_EXPR = "() => document.querySelector('[name=cf-turnstile-response]')?.value ?? null"  # noqa: S105 - CSS selector, not a secret

BrowserDep = Annotated[BrowserDepClass, Depends(get_browser)]


@router.get("/", include_in_schema=False)
def read_root():
    """Redirect to /docs."""
    logger.debug("Redirecting to /docs")
    return RedirectResponse(url="/docs", status_code=301)


_ws_lock = asyncio.Lock()


@router.get("/ws_endpoint")
async def ws_endpoint(request: Request) -> dict[str, str]:
    """Launch the WebSocket browser on first call; 503 when BROWSER_WS_HOST is unset."""
    if not BROWSER_WS_HOST:
        raise HTTPException(status_code=503, detail="WebSocket mode is disabled")
    app = request.app
    server = ws.current_server(app)
    launch: asyncio.Task | None = None
    if server is None or server is ws.LAUNCHING:
        async with _ws_lock:
            # The launch decision is re-made under the lock (audit M4); the slot
            # is marked before leaving the lock so a caller cancelled mid-launch
            # cannot rewind it (audit M-launch): the task owns the launch and
            # every waiter follows it through asyncio.shield instead.
            server = ws.current_server(app)
            if server is None:
                app.state.ws_server = ws.LAUNCHING
                launch = asyncio.create_task(ws.launch_once(app))
                app.state.ws_launch_task = launch
            elif server is ws.LAUNCHING:
                launch = getattr(app.state, "ws_launch_task", None)
                if launch is None or launch.done():
                    app.state.ws_server = None
                    server = None
                    app.state.ws_server = ws.LAUNCHING
                    launch = asyncio.create_task(ws.launch_once(app))
                    app.state.ws_launch_task = launch
        try:
            await asyncio.shield(launch)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            raise HTTPException(
                status_code=502, detail=f"Browser launch failed: {e}"
            ) from e
        server = ws.current_server(app)
        if server is None or server is ws.LAUNCHING:
            raise HTTPException(status_code=502, detail="Browser launch failed")
    watcher = getattr(app.state, "ws_idle_task", None)
    if watcher is None or watcher.done():
        # A watcher that died (e.g. a failed close) is replaced on the next
        # discovery instead of leaving the browser unswept (audit M-watcher).
        app.state.ws_idle_task = asyncio.create_task(ws.watch_ws_idle(app))
    return {"wsEndpoint": server.ws_endpoint}


@router.get("/health")
async def health_check(sb: BrowserDep):
    """Health check endpoint."""
    health_check_request = await read_item(
        LinkRequest.model_construct(url="https://google.com"),
        sb,
    )

    if health_check_request.status != "ok":
        raise HTTPException(
            status_code=500,
            detail="Health check failed",
        )

    return HealthcheckResponse(user_agent=health_check_request.solution.user_agent)


async def _validate_link_request(raw_request: Request) -> None:
    """Validate /v1 JSON body before Depends(get_browser) launches a browser."""
    try:
        payload = await raw_request.json()
        LinkRequest.model_validate(payload)
    except json.JSONDecodeError as exc:
        raise RequestValidationError(
            [
                {
                    "type": "json_invalid",
                    "loc": ("body", exc.pos),
                    "msg": "JSON decode error",
                    "input": {},
                    "ctx": {"error": exc.msg},
                }
            ],
            body=exc.doc,
        ) from exc
    except ValidationError as exc:
        raise RequestValidationError(exc.errors()) from exc


@router.post(
    "/v1",
    dependencies=[Depends(_validate_link_request)],
    operation_id="read_item_v1_post",
)
async def read_item(request: LinkRequest, dep: BrowserDep) -> LinkResponse:
    """Handle POST requests."""
    start_time = int(time.time() * 1000)
    timer = TimeoutTimer(duration=request.max_timeout)
    request.url = request.url.replace('"', "").strip()

    await setup_routes(request, dep)

    try:
        page_request = await _navigate_and_solve(dep, request, timer)
    except (TimeoutError, PlaywrightTimeoutError) as e:
        logger.error("Timed out while loading the page or solving the challenge")
        raise HTTPException(
            status_code=408,
            detail="Timed out while loading the page or solving the challenge",
        ) from e
    except PlaywrightError as e:
        logger.error("Could not reach the target: %s", e)
        raise HTTPException(
            status_code=502,
            detail=f"Could not reach the target: {e}",
        ) from e

    try:
        wait_expr = request.wait_for or (TURNSTILE_WAIT if request.evaluate else None)
        if wait_expr:
            budget = remaining_ms(timer)
            if budget <= 0:
                raise TimeoutError()
            await dep.page.wait_for_function(wait_expr, timeout=budget)
        evaluated = None
        if request.evaluate:
            # Enforce the caller's deadline ourselves: no grace evaluation once
            # it is spent (the dependency only checks after a failed iteration,
            # so an unbounded window could evaluate seconds past maxTimeout).
            if remaining_ms(timer) <= 0:
                raise TimeoutError()
            async with asyncio.timeout(remaining_ms(timer) / 1000):
                # Byparr reads the token so the caller's script does not repeat the lookup.
                turnstile = await dep.page.evaluate(TURNSTILE_TOKEN_EXPR)
                evaluated = await dep.page.evaluate(
                    request.evaluate, {"turnstile": turnstile, "args": request.args}
                )
    except (TimeoutError, PlaywrightTimeoutError) as e:
        logger.error("Timed out while waiting for the page condition or running evaluate")
        raise HTTPException(
            status_code=408,
            detail="Timed out while waiting for the page condition or running evaluate",
        ) from e
    except PlaywrightError as e:
        logger.error("Evaluate failed: %s", e)
        raise HTTPException(status_code=502, detail=f"Evaluate failed: {e}") from e

    cookie_urls = [request.url]
    if dep.page.url and dep.page.url not in cookie_urls:
        cookie_urls.append(dep.page.url)
    cookies = await dep.context.cookies(cookie_urls)
    content_type, response_content = await build_response_content(
        dep.page,
        request,
        page_request,
    )

    user_agent = (
        page_request.request.headers.get("user-agent") or "" if page_request else ""
    )

    return LinkResponse(
        message="Success",
        solution=Solution(
            user_agent=user_agent,
            url=dep.page.url,
            status=page_request.status,
            cookies=cookies,
            headers=page_request.headers if page_request else {},
            response=response_content,
            content_type=content_type,
            evaluated=evaluated,
        ),
        start_timestamp=start_time,
    )


async def setup_routes(request: LinkRequest, dep: BrowserDep) -> None:
    """Install request routes for media blocking."""
    if request.block_media:

        async def block_media_route(route: Route) -> None:
            if route.request.resource_type in ("image", "media", "font"):
                await route.abort()
            else:
                # ponytail: routes run LIFO, so the one-shot POST handler (registered
                # later) runs FIRST; fallback() (not continue_) hands control to this
                # media route after it.
                await route.fallback()

        await dep.page.route("**/*", block_media_route)


@asynccontextmanager
async def _post_navigation_route(
    dep: BrowserDep,
    request: LinkRequest,
) -> AsyncIterator[None]:
    """Intercept the initial main-frame navigation and rewrite it as a form POST."""
    if request.cmd != "request.post":
        yield
        return

    handled = False

    async def post_route(route: Route) -> None:
        nonlocal handled
        if (
            not handled
            and route.request.is_navigation_request()
            and route.request.frame == dep.page.main_frame
        ):
            handled = True
            headers = {
                k: v
                for k, v in route.request.headers.items()
                if k.lower() not in ("content-type", "content-length")
            }
            headers["content-type"] = "application/x-www-form-urlencoded"
            await route.continue_(
                method="POST",
                post_data=request.post_data or "",
                headers=headers,
            )
            return
        await route.fallback()

    await dep.page.route("**/*", post_route)
    try:
        yield
    finally:
        await dep.page.unroute("**/*", post_route)


async def _navigate_and_solve(
    dep: BrowserDep,
    request: LinkRequest,
    timer: TimeoutTimer,
) -> Response:
    """Navigate to the URL, solve a challenge if one is up, then wait for network idle."""
    page = dep.page
    pending = committed = None

    def on_response(response: Response) -> None:
        nonlocal pending
        if response.request.is_navigation_request() and response.frame == page.main_frame:
            pending = response

    def on_navigation(frame: Frame) -> None:
        nonlocal pending, committed
        if frame == page.main_frame and pending and urldefrag(pending.url).url == urldefrag(frame.url).url:
            committed, pending = pending, None

    page.on("response", on_response)
    page.on("framenavigated", on_navigation)
    try:
        async with _post_navigation_route(dep, request):
            initial = await page.goto(request.url, timeout=remaining_ms(timer))
        await page.wait_for_load_state(state="domcontentloaded", timeout=remaining_ms(timer))
        if await challenge_present(page):
            await solve_challenge(page, timer)
        await _wait_for_networkidle(dep, timer)
        final = committed or initial
        if final is None:
            raise HTTPException(status_code=502, detail="No HTTP response for the target document")
        return final
    finally:
        page.remove_listener("framenavigated", on_navigation)
        page.remove_listener("response", on_response)


async def _wait_for_networkidle(dep: BrowserDep, timer: TimeoutTimer) -> None:
    """Wait for network idle, tolerating post-DOM-load stalls."""
    try:
        await dep.page.wait_for_load_state("networkidle", timeout=remaining_ms(timer))
    except PlaywrightTimeoutError:
        logger.info(
            "networkidle timed out after domcontentloaded; continuing with loaded page"
        )
