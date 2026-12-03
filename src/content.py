import asyncio
import base64
from contextlib import suppress

from invisible_playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page, Response

from src.models import LinkRequest
from src.utils import TimeoutTimer, logger


async def build_response_content(
    page: Page,
    request: LinkRequest,
    page_response: Response,
    initial_response: Response | None,
    timer: TimeoutTimer,
) -> tuple[str, str]:
    """Build (content_type, response_content) from the settled page."""
    if request.return_only_cookies:
        return "text/html", ""

    if page_response.headers.get("content-type", "").startswith("application/pdf"):
        if page_response is initial_response:
            return await fetch_pdf_content(page)
        # The committed headers can identify a PDF after goto returned HTML.
        # Reuse that response because another GET could return different bytes.
        if (content := await _read_committed_pdf(page_response, timer)) is not None:
            return "application/pdf", content

    return "text/html", await page.content()


async def _read_committed_pdf(response: Response, timer: TimeoutTimer) -> str | None:
    remaining = timer.remaining()
    if not remaining:
        return None
    with suppress(PlaywrightError, TimeoutError):
        async with asyncio.timeout(remaining):
            body = await response.body()
        if body.startswith(b"%PDF-"):
            return base64.b64encode(body).decode("ascii")
    return None


async def fetch_pdf_content(page: Page) -> tuple[str, str]:
    """Fetch raw PDF bytes as base64, falling back to viewer HTML on failure."""
    try:
        fetch_response = await page.request.fetch(page.url)
        response_content = base64.b64encode(await fetch_response.body()).decode("ascii")
    except Exception:
        logger.exception("Failed to fetch PDF bytes, falling back to viewer HTML")
        return "text/html", await page.content()
    return "application/pdf", response_content
