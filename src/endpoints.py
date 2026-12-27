import asyncio
import time
import warnings
from http import HTTPStatus
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import RedirectResponse
from invisible_playwright.async_api import Error as PlaywrightError
from invisible_playwright.async_api import TimeoutError as PlaywrightTimeoutError
from playwright.async_api import Download, Page, Response

from src.challenge import challenge_present, solve_challenge
from src.content import (
    DISPLAYED_FILES,
    build_response_content,
    has_type,
    read_download,
)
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


@router.get("/", include_in_schema=False)
def read_root():
    """Redirect to /docs."""
    logger.debug("Redirecting to /docs")
    return RedirectResponse(url="/docs", status_code=301)


@router.get("/health")
async def health_check() -> HealthcheckResponse:
    """Report that the server is up, without starting a browser."""
    return HealthcheckResponse()


@router.post("/v1")
async def read_item(request: LinkRequest, dep: BrowserDep) -> LinkResponse:
    """Handle POST requests."""
    start_time = int(time.time() * 1000)
    timer = TimeoutTimer(duration=request.max_timeout)
    request.url = request.url.replace('"', "").strip()

    await setup_routes(request, dep)

    try:
        page_request, download = await _navigate_and_solve(dep, request, timer)
        final_url = download.url if download else dep.page.url
        cookie_urls = [request.url]
        if final_url and final_url not in cookie_urls:
            cookie_urls.append(final_url)
        cookies = await dep.context.cookies(cookie_urls)
        if download:
            content_type, response_content = await read_download(
                download, request, page_request, timer
            )
        else:
            content_type, response_content = await build_response_content(
                dep.page,
                request,
                page_request,
                timer,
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

    user_agent = (
        page_request.request.headers.get("user-agent") or "" if page_request else ""
    )

    return LinkResponse(
        message="Success",
        solution=Solution(
            user_agent=user_agent,
            url=download.url if download else dep.page.url,
            status=HTTPStatus.OK,
            cookies=cookies,
            headers=page_request.headers if page_request else {},
            response=response_content,
            content_type=content_type,
        ),
        start_timestamp=start_time,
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


def _without_fragment(url: str) -> str:
    return url.partition("#")[0]


def _watch_for_download(
    page: Page,
) -> tuple[asyncio.Future[Download], dict[str, Response]]:
    """Catch the page's first download and its navigation responses by URL."""
    download = asyncio.get_running_loop().create_future()
    responses = {}

    def on_download(started: Download) -> None:
        if not download.done():
            download.set_result(started)

    def on_response(response: Response) -> None:
        if response.request.is_navigation_request():
            responses[_without_fragment(response.url)] = response

    page.on("download", on_download)
    page.on("response", on_response)
    return download, responses


async def _navigate_and_solve(
    dep: BrowserDep,
    request: LinkRequest,
    timer: TimeoutTimer,
) -> tuple[Response | None, Download | None]:
    """Open the URL past any challenge; return its response and any file."""
    page = dep.page
    download, responses = _watch_for_download(page)
    landing = None

    def current_document() -> Response | None:
        return responses.get(_without_fragment(page.url), landing)

    try:
        landing = await page.goto(
            request.url, wait_until="commit", timeout=remaining_ms(timer)
        )
    except PlaywrightError as e:
        if "Download is starting" not in str(e):
            raise
        downloading = True
    else:
        downloading = not has_type(
            current_document(), DISPLAYED_FILES
        ) and not await _load_page(page, timer, download)

    if not downloading:
        if not has_type(current_document(), DISPLAYED_FILES):
            await _wait_for_networkidle(dep, timer)
        return current_document(), None

    async with asyncio.timeout(timer.remaining()):
        started = await download
    return responses.get(_without_fragment(started.url)), started


async def _load_page(page: Page, timer: TimeoutTimer, download: asyncio.Future) -> bool:
    """Load an HTML page past any challenge; False means it became a download."""
    for state in ("domcontentloaded", "load"):
        await page.wait_for_load_state(state=state, timeout=remaining_ms(timer))
        async with asyncio.timeout(timer.remaining()):
            challenged = await challenge_present(page)
        if challenged:
            return await solve_challenge(page, timer, download)
    return True


async def _wait_for_networkidle(dep: BrowserDep, timer: TimeoutTimer) -> None:
    """Wait for network idle, tolerating post-DOM-load stalls."""
    try:
        await dep.page.wait_for_load_state("networkidle", timeout=remaining_ms(timer))
    except PlaywrightTimeoutError:
        logger.info(
            "networkidle timed out after domcontentloaded; continuing with loaded page"
        )
