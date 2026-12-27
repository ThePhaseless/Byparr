import asyncio
import base64
import re

from invisible_playwright.async_api import Error as PlaywrightError
from playwright.async_api import Download, Page, Request, Response

from src.models import LinkRequest
from src.utils import TimeoutTimer, logger

PDF = ("application/pdf",)
PLAYED_MEDIA = ("video/", "audio/")
DISPLAYED_FILES = ("image/", *PLAYED_MEDIA, *PDF)
# The namespace makes the anchor work in an SVG document; with a #fragment left in
# its href, Firefox downloads nothing.
DOWNLOAD_DOCUMENT = """() => {
    const a = document.createElementNS("http://www.w3.org/1999/xhtml", "a");
    a.href = location.href.split("#")[0];
    a.download = "";
    (document.body || document.documentElement).append(a);
    a.click();
}"""
READ_PDF = """async () => {
    const pause = () => new Promise((resolve) => setTimeout(resolve, 50));
    while (!window.PDFViewerApplication?.pdfLoadingTask) await pause();
    const locked = async () => {
        while (!document.getElementById("passwordDialog")?.open) await pause();
        throw new Error("The PDF needs a password");
    };
    const pdf = await Promise.race([
        PDFViewerApplication.pdfLoadingTask.promise,
        locked(),
    ]);
    const data = await pdf.getData();
    return new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(reader.result.split(",")[1]);
        reader.onerror = () => reject(reader.error);
        reader.readAsDataURL(new Blob([data]));
    });
}"""


def has_type(response: Response | None, types: tuple[str, ...]) -> bool:
    """Report whether the response's content type starts with one of the given ones."""
    content_type = response.headers.get("content-type", "") if response else ""
    return content_type.lower().startswith(types)


def _forbids_downloads(document: Response) -> bool:
    """Report whether a CSP sandbox makes the browser refuse to download the document."""
    policy = document.headers.get("content-security-policy", "").lower()
    directives = [directive.split() for directive in re.split("[;,]", policy)]
    # Without allow-same-origin the anchor's download attribute is ignored.
    return any(
        directive[:1] == ["sandbox"]
        and not {"allow-downloads", "allow-same-origin"} <= set(directive)
        for directive in directives
    )


async def _wait_until_received(page: Page, request: Request) -> None:
    """Wait like Response.finished(), which never returns for a failed request."""
    ended = asyncio.Event()

    def on_request_end(other: Request) -> None:
        if other is request:
            ended.set()

    page.on("requestfinished", on_request_end)
    page.on("requestfailed", on_request_end)
    if request.timing["responseEnd"] == -1:
        await ended.wait()
    if request.failure:
        raise PlaywrightError(request.failure)


async def _download_document(page: Page, document: Response) -> Download:
    """Download the shown document; raise when the browser refuses to, as it does silently."""
    started = asyncio.get_running_loop().create_future()
    redirects = set()

    def on_download(download: Download) -> None:
        if not started.done():
            started.set_result(download)

    def on_response(response: Response) -> None:
        if response.status in range(300, 400):
            redirects.add(response.request)

    def on_request_end(request: Request) -> None:
        if (
            request.is_navigation_request()
            and request is not document.request
            and request not in redirects
            and not started.done()
        ):
            started.set_exception(PlaywrightError("The browser refused to download it"))

    page.on("download", on_download)
    page.on("response", on_response)
    page.on("requestfinished", on_request_end)
    page.on("requestfailed", on_request_end)
    # evaluate() fails when the document is swapped right after the commit.
    await page.evaluate_read(DOWNLOAD_DOCUMENT)
    return await started


async def _read_displayed(page: Page, document: Response) -> str:
    """Return the shown file as base64."""
    # shortcut: sandboxed media ends in a 408 when the player pauses its loading, and in
    # a 502 when the player seeks in it or it is over 10 MB; needs an engine that can
    # download from a sandboxed document.
    if _forbids_downloads(document) or not has_type(document, PLAYED_MEDIA):
        await _wait_until_received(page, document.request)
        try:
            return base64.b64encode(await document.body()).decode("ascii")
        except PlaywrightError as e:
            logger.debug("The browser no longer holds the file: %s", e)
        if has_type(document, PDF):
            return await page.evaluate_read(READ_PDF)

    download = await _download_document(page, document)
    return await _read_file(download)


async def _read_file(download: Download) -> str:
    # shortcut: a transfer that breaks halfway is a 408, as the engine emits no event
    # for it and path() never returns; fail at once when the engine reports it.
    path = await download.path()
    body = await asyncio.to_thread(path.read_bytes)
    return base64.b64encode(body).decode("ascii")


async def build_response_content(
    page: Page,
    request: LinkRequest,
    page_request: Response | None,
    timer: TimeoutTimer,
) -> tuple[str, str]:
    """Build (content_type, response_content) from the settled page."""
    if request.return_only_cookies:
        return "text/html", ""

    if page_request and has_type(page_request, DISPLAYED_FILES):
        async with asyncio.timeout(timer.remaining()):
            body = await _read_displayed(page, page_request)
        return page_request.headers["content-type"], body

    return "text/html", await page.content()


async def read_download(
    download: Download,
    request: LinkRequest,
    page_request: Response | None,
    timer: TimeoutTimer,
) -> tuple[str, str]:
    """Build (content_type, response_content) from the downloaded file."""
    if request.return_only_cookies:
        return "text/html", ""

    async with asyncio.timeout(timer.remaining()):
        body = await _read_file(download)

    content_type = page_request.headers.get("content-type", "") if page_request else ""
    if not content_type or content_type.lower().startswith("text/html"):
        content_type = "application/octet-stream"
    return content_type, body
