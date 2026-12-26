import base64

from playwright.async_api import Page

from src.models import LinkRequest
from src.utils import logger


async def build_response_content(
    page: Page,
    request: LinkRequest,
    page_request: object,
) -> tuple[str, str]:
    """Build (content_type, response_content) from the settled page."""
    if request.return_only_cookies:
        return "text/html", ""

    if page_request and page_request.headers.get("content-type", "").startswith(
        "application/pdf"
    ):
        return await fetch_pdf_content(page)

    if await is_image_document(page):
        return await fetch_image_content(page)

    return "text/html", await page.content()


async def fetch_pdf_content(page: Page) -> tuple[str, str]:
    """Fetch raw PDF bytes as base64, falling back to viewer HTML on failure."""
    try:
        fetch_response = await page.request.fetch(page.url)
        response_content = base64.b64encode(await fetch_response.body()).decode("ascii")
    except Exception:
        logger.exception("Failed to fetch PDF bytes, falling back to viewer HTML")
        return "text/html", await page.content()
    return "application/pdf", response_content


# Reads the shown image from the browser cache inside the page: invisible_playwright
# refuses page.request.fetch, and after a challenge the navigation response is the
# interstitial's, so neither gives the image bytes.
READ_IMAGE_JS = """async () => {
    const blob = await (await fetch(location.href)).blob();
    const data = await new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(reader.result);
        reader.onerror = () => reject(reader.error);
        reader.readAsDataURL(blob);
    });
    return [blob.type, data.slice(data.indexOf(",") + 1)];
}"""


async def is_image_document(page: Page) -> bool:
    """Report whether the page shows an image (also after a challenge redirect)."""
    try:
        content_type = await page.evaluate("document.contentType")
    except Exception:
        return False
    return isinstance(content_type, str) and content_type.startswith("image/")


async def fetch_image_content(page: Page) -> tuple[str, str]:
    """Return the shown image as base64, falling back to viewer HTML on failure."""
    try:
        content_type, response_content = await page.evaluate(READ_IMAGE_JS)
    except Exception:
        logger.exception("Failed to read image bytes, falling back to viewer HTML")
        return "text/html", await page.content()
    return content_type, response_content
