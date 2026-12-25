import asyncio
import time
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from http import HTTPStatus
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import RedirectResponse
from invisible_playwright.async_api import Error as PlaywrightError
from invisible_playwright.async_api import TimeoutError as PlaywrightTimeoutError
from playwright.async_api import Page, Response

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

warnings.filterwarnings("ignore", category=SyntaxWarning)


router = APIRouter()

BrowserDep = Annotated[BrowserDepClass, Depends(get_browser)]
NO_DOCUMENT_STATUSES = (HTTPStatus.NO_CONTENT, HTTPStatus.RESET_CONTENT)


@router.get("/", include_in_schema=False)
def read_root():
    """Redirect to /docs."""
    logger.debug("Redirecting to /docs")
    return RedirectResponse(url="/docs", status_code=301)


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


@router.post("/v1")
async def read_item(request: LinkRequest, dep: BrowserDep) -> LinkResponse:
    """Return HTTP 200 on success and report the target HTTP code in solution.status."""
    start_time = int(time.time() * 1000)
    timer = TimeoutTimer(duration=request.max_timeout)
    request.url = request.url.replace('"', "").strip()

    await setup_routes(request, dep)

    navigation = _DocumentNavigation(dep.page)
    try:
        with navigation.observe():
            initial_response = await _navigate_and_solve(
                dep, request, timer, navigation
            )
            solution = await _read_stable_solution(
                dep, request, timer, navigation, initial_response
            )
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
    return LinkResponse(
        message="Success", solution=solution, start_timestamp=start_time
    )


class _DocumentNavigation:
    def __init__(self, page: Page):
        self.page = page
        self.pending_response: Response | None = None
        self._responses: dict[object, Response] = {}
        self._committed_document = False
        self._committed_request: object | None = None
        self.generation = 0

    @contextmanager
    def observe(self) -> Iterator[None]:
        """Track main-frame commits until the response has been assembled."""
        # InvisiblePlaywright's frame emitter carries the request channel and
        # distinguishes new documents from history-only navigations.
        frame = getattr(self.page.main_frame, "_impl_obj", None)
        events = getattr(frame, "_event_emitter", None)
        if events is None:
            raise HTTPException(
                status_code=HTTPStatus.BAD_GATEWAY,
                detail="The browser cannot report document commits",
            )
        self.page.on("response", self._record_response)
        events.on("navigated", self._record_navigation)
        try:
            yield
        finally:
            events.remove_listener("navigated", self._record_navigation)
            self.page.remove_listener("response", self._record_response)

    def _record_response(self, response: Response) -> None:
        if not response.request.is_navigation_request():
            return
        try:
            frame = response.request.frame
        except PlaywrightError:
            # Playwright can receive a response before it associates the frame.
            return
        if frame == self.page.main_frame:
            self.pending_response = response
            request = getattr(response.request, "_impl_obj", None)
            if request is not None:
                self._responses[request] = response

    def _record_navigation(self, event: dict[str, object]) -> None:
        if "error" in event:
            return
        self.generation += 1
        if "newDocument" in event:
            self._committed_document = True
            document = event["newDocument"]
            channel = document.get("request") if isinstance(document, dict) else None
            self._committed_request = getattr(channel, "_object", None)

    def document_response(self, initial_response: Response | None) -> Response | None:
        """Return the HTTP response for the current document, when it has one."""
        if not self._committed_document:
            return initial_response
        request = self._committed_request
        if request is None:
            return None
        if initial_response is not None and (
            getattr(initial_response.request, "_impl_obj", None) is request
        ):
            return initial_response
        return self._responses.get(request)


async def _read_stable_solution(
    dep: BrowserDepClass,
    request: LinkRequest,
    timer: TimeoutTimer,
    navigation: _DocumentNavigation,
    initial_response: Response | None,
) -> Solution:
    # Preserve the first read after a tolerated networkidle timeout. Bound any retry
    # by the original timer if a navigation interrupts that read.
    async with asyncio.timeout(None) as retry_deadline:
        while True:
            generation = navigation.generation
            response = navigation.document_response(initial_response)
            try:
                solution = await _read_solution(
                    dep, request, response, initial_response, timer
                )
            except PlaywrightError:
                if generation == navigation.generation:
                    raise
            else:
                if generation == navigation.generation:
                    return solution

            remaining = timer.remaining()
            if not remaining:
                raise TimeoutError
            retry_deadline.reschedule(asyncio.get_running_loop().time() + remaining)


async def _read_solution(
    dep: BrowserDepClass,
    request: LinkRequest,
    page_response: Response | None,
    initial_response: Response | None,
    timer: TimeoutTimer,
) -> Solution:
    if page_response is None:
        raise HTTPException(
            status_code=HTTPStatus.BAD_GATEWAY,
            detail="The target did not return an HTTP response",
        )

    no_document = page_response.status in NO_DOCUMENT_STATUSES
    page_url = page_response.url if no_document else dep.page.url
    cookie_urls = [request.url]
    if page_url and page_url not in cookie_urls:
        cookie_urls.append(page_url)
    cookies = await dep.context.cookies(cookie_urls)
    if no_document:
        content_type, response_content = "text/html", ""
    else:
        content_type, response_content = await build_response_content(
            dep.page,
            request,
            page_response,
            initial_response,
            timer,
        )

    return Solution(
        user_agent=page_response.request.headers.get("user-agent") or "",
        url=page_url,
        status=page_response.status,
        cookies=cookies,
        headers=page_response.headers,
        response=response_content,
        content_type=content_type,
    )


async def setup_routes(request: LinkRequest, dep: BrowserDep) -> None:
    """Install request routes for media blocking."""
    if request.block_media:

        async def block_media_route(route) -> None:
            if route.request.resource_type in ("image", "media", "font"):
                await route.abort()
            else:
                await route.continue_()

        await dep.page.route("**/*", block_media_route)


async def _navigate_and_solve(
    dep: BrowserDep,
    request: LinkRequest,
    timer: TimeoutTimer,
    navigation: _DocumentNavigation,
) -> Response | None:
    """Navigate to the URL, solve a challenge if one is up, then wait for network idle."""
    page = dep.page
    try:
        initial_response = await page.goto(request.url, timeout=remaining_ms(timer))
    except PlaywrightError as e:
        # Firefox aborts document navigation for HTTP responses with no content.
        pending = navigation.pending_response
        if (
            "NS_BINDING_ABORTED" in str(e)
            and pending is not None
            and pending.status in NO_DOCUMENT_STATUSES
        ):
            return pending
        raise

    await page.wait_for_load_state(
        state="domcontentloaded", timeout=remaining_ms(timer)
    )
    if await challenge_present(page):
        await solve_challenge(page, timer)
    await _wait_for_networkidle(dep, timer)
    return initial_response


async def _wait_for_networkidle(dep: BrowserDep, timer: TimeoutTimer) -> None:
    """Wait for network idle, tolerating post-DOM-load stalls."""
    try:
        await dep.page.wait_for_load_state("networkidle", timeout=remaining_ms(timer))
    except PlaywrightTimeoutError:
        logger.info(
            "networkidle timed out after domcontentloaded; continuing with loaded page"
        )
