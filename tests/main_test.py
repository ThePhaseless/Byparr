import asyncio
import base64
from http import HTTPStatus
from json import JSONDecodeError
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

import httpx2
import pytest
from fastapi import HTTPException
from invisible_playwright.async_api import Error as PlaywrightError
from invisible_playwright.async_api import TimeoutError as PlaywrightTimeoutError
from starlette.testclient import TestClient

from main import app
from src.challenge import CF_INTERSTITIAL_INDICATORS_SELECTORS
from src.endpoints import health_check, read_item
from src.models import LinkRequest
from src.utils import BrowserDepClass, TimeoutTimer, get_browser, remaining_ms

client = TestClient(app)

test_websites = [
    "https://ext.to/",
    # "https://www.ygg.re/",
    "https://extratorrent.st/",
    "https://speed.cd/login",
    'https://www.yggtorrent.top/engine/search?do=search&order=desc&sort=publish_date&name="UNESCAPED"+"DOUBLEQUOTES"&category=2145',
    "https://1337x.to/home/",
    "http://1337x.to/home/",
]


@pytest.mark.parametrize("website", test_websites)
def test_bypass(website: str):
    """
    Tests if the service can bypass cloudflare/DDOS-GUARD on given websites.

    This test is skipped if the website is not reachable or does not have cloudflare/DDOS-GUARD.
    """
    test_request = httpx2.get(
        website,
    )
    if (
        test_request.status_code >= HTTPStatus.INTERNAL_SERVER_ERROR
        and "Just a moment..." not in test_request.text
    ):
        try:
            error_details = test_request.json()
        except JSONDecodeError:
            error_details = test_request.text
        pytest.skip(
            f"Skipping {website} - ({test_request.status_code}) {error_details}"
        )

    response = client.post(
        "/v1",
        json=LinkRequest.model_construct(
            url=website, cmd="request.get", max_timeout=60
        ).model_dump(),
    )

    assert response.status_code == HTTPStatus.OK
    solution = response.json()["solution"]
    assert "_cf_chl_opt" not in solution["response"]
    assert "__cf_chl" not in solution["url"]


def test_json_api():
    """
    JSON APIs must return 200, not crash on the UA evaluate.

    Firefox renders application/json in a built-in viewer whose CSP blocks
    Playwright's eval-based evaluate() (issue #394). The browser must be
    launched with the viewer disabled so /v1 works and returns the raw JSON.
    """
    url = "https://api.ipify.org?format=json"
    test_request = httpx2.get(url)
    if test_request.status_code >= HTTPStatus.INTERNAL_SERVER_ERROR:
        pytest.skip(
            f"Skipping JSON API test - upstream error ({test_request.status_code})"
        )

    response = client.post(
        "/v1",
        json=LinkRequest.model_construct(url=url, cmd="request.get").model_dump(),
    )

    if response.status_code == HTTPStatus.REQUEST_TIMEOUT:
        pytest.skip("Skipping JSON API test - timed out (upstream issue)")

    assert response.status_code == HTTPStatus.OK
    solution = response.json()["solution"]
    assert solution["userAgent"]
    assert '"ip"' in solution["response"]


def test_lifespan_warms_up_before_serving():
    """Uvicorn opens the port only after the GeoIP warm-up has finished."""
    with patch("main.warm_up", new=AsyncMock()) as warm, TestClient(app) as local:
        warm.assert_awaited_once()
        assert (
            local.get("/", follow_redirects=False).status_code
            == HTTPStatus.MOVED_PERMANENTLY
        )


def test_health_check():
    """
    Tests the health check endpoint.

    This test ensures that the health check
    endpoint returns HTTPStatus.OK.
    """
    response = client.get("/health")
    assert response.status_code == HTTPStatus.OK


def test_pdf_handling():
    """Tests that PDF URLs return the raw PDF bytes, not the Firefox viewer HTML."""
    pdf_url = "https://mondaymandala.com/wp-content/uploads/Mickey-And-Minnie-Mouse-Holding-An-Easter-Egg-Basket-Coloring-Page-For-Kids.pdf"
    response = client.post(
        "/v1",
        json=LinkRequest.model_construct(url=pdf_url, cmd="request.get").model_dump(),
    )
    if response.status_code == HTTPStatus.REQUEST_TIMEOUT:
        pytest.skip("Skipping PDF test - timed out (upstream issue)")
    assert response.status_code == HTTPStatus.OK
    solution = response.json()["solution"]
    if solution.get("contentType") != "application/pdf":
        pytest.skip(
            "Skipping PDF test - PDF bytes could not be fetched (upstream issue)"
        )
    assert solution["response"]  # non-empty base64

    decoded = base64.b64decode(solution["response"])
    assert decoded[:5] == b"%PDF-"


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"max_timeout": 60}, 60),  # native API: seconds
        ({"maxTimeout": 60}, 60),  # FlareSolverr alias, seconds-range value
        ({"maxTimeout": 60000}, 60),  # FlareSolverr alias: milliseconds
        ({"maxTimeout": 55000}, 55),
        ({"maxTimeout": 1000}, 1),
        ({}, 60),  # default
    ],
)
def test_max_timeout_normalization(payload: dict, expected: int):
    """MaxTimeout must accept FlareSolverr's milliseconds while keeping seconds."""
    request = LinkRequest(url="https://example.com", **payload)
    assert request.max_timeout == expected


def fake_dep(
    *,
    fail_states: set[str] | None = None,
    challenged: bool = False,
    marker_counts: list[int] | None = None,
    widget_box: dict[str, float] | None = None,
    widget_error: Exception | None = None,
    user_agent: str | None = "UnitTestBrowser/1.0",
) -> BrowserDepClass:
    """Build a browser dependency pair backed by mocks."""
    page = AsyncMock()
    page.on = MagicMock()
    page.remove_listener = MagicMock()
    page.main_frame = MagicMock(_impl_obj=SimpleNamespace(_event_emitter=MagicMock()))
    page.url = "https://example.test/login"
    page.goto.return_value = MagicMock(
        status=HTTPStatus.OK,
        headers={"content-type": "text/html"},
        request=MagicMock(headers={"user-agent": user_agent} if user_agent else {}),
    )
    page.title.return_value = "Login"
    page.content.return_value = "<html><title>Login</title></html>"
    remaining = list(marker_counts or [])

    def count_for(selector: str) -> int:
        """Answer the marker check from the script, else from `challenged`."""
        if selector not in CF_INTERSTITIAL_INDICATORS_SELECTORS or not remaining:
            return 1 if challenged else 0
        return remaining.pop(0) if len(remaining) > 1 else remaining[0]

    def locator(selector: str) -> MagicMock:
        handle = MagicMock()
        handle.count = AsyncMock(side_effect=lambda: count_for(selector))
        handle.first.bounding_box = AsyncMock(
            return_value=widget_box, side_effect=widget_error
        )
        handle.first.input_value = AsyncMock(return_value="")
        return handle

    page.locator = MagicMock(side_effect=locator)

    def wait_for_load_state(state: str, **_kwargs: object) -> None:
        """Fail the wait when asked for a configured state."""
        if state in (fail_states or set()):
            message = "load state wait timed out"
            raise PlaywrightTimeoutError(message)

    page.wait_for_load_state.side_effect = wait_for_load_state

    context = AsyncMock()
    context.cookies.return_value = []
    return BrowserDepClass(page=page, context=context)


def emit_page_event(dep: BrowserDepClass, event: str, value: object) -> None:
    """Send an event to the handler that was registered for it."""
    handlers = dict(call.args for call in dep.page.on.call_args_list)
    handlers[event](value)


def frame_events(dep: BrowserDepClass) -> MagicMock:
    """Get the mocked navigation emitter from InvisiblePlaywright's frame."""
    return dep.page.main_frame._impl_obj._event_emitter  # noqa: SLF001


def navigate_main_frame(
    dep: BrowserDepClass,
    url: str,
    *,
    response: MagicMock | None = None,
    new_document: bool = False,
) -> None:
    """Emit a new-document commit or same-document navigation as Firefox would."""
    dep.page.url = dep.page.main_frame.url = url
    event: dict[str, object] = {"url": url}
    if response is not None:
        event["newDocument"] = {
            "request": SimpleNamespace(_object=response.request._impl_obj),  # noqa: SLF001
        }
    elif new_document:
        event["newDocument"] = {}
    handlers = dict(call.args for call in frame_events(dep).on.call_args_list)
    handlers["navigated"](event)


def mock_document_response(
    dep: BrowserDepClass, url: str, status: HTTPStatus
) -> MagicMock:
    """Build a response for a main-frame navigation."""
    response = MagicMock(
        url=url,
        status=status,
        headers={"content-type": "text/html"},
        request=MagicMock(_impl_obj=object()),
    )
    response.request.headers = {"user-agent": "UnitTestBrowser/1.0"}
    response.request.is_navigation_request.return_value = True
    response.request.frame = dep.page.main_frame
    return response


@pytest.mark.asyncio
async def test_networkidle_timeout_after_domcontentloaded_returns_content():
    """Pages that never go idle after DOM load must still return their content."""
    dep = fake_dep(fail_states={"networkidle"})
    response = await read_item(
        LinkRequest(url="https://example.test/login"),
        dep,
    )

    assert response.status == "ok"
    assert response.solution.response == "<html><title>Login</title></html>"


@pytest.mark.asyncio
async def test_html_is_read_after_a_js_redirect_lands():
    """A non-Cloudflare guard that redirects during the idle wait must not leak (#418)."""
    dep = fake_dep()
    dep.page.content.return_value = "<html><title>Checking</title></html>"
    load_state = dep.page.wait_for_load_state.side_effect

    def redirect_while_idling(state: str, **kwargs: object) -> None:
        load_state(state, **kwargs)
        if state == "networkidle":
            target_url = "https://example.test/article"
            dep.page.content.return_value = "<html><title>Article</title></html>"
            final_response = mock_document_response(dep, target_url, HTTPStatus.GONE)
            final_response.headers["x-document"] = "article"
            emit_page_event(dep, "response", final_response)
            navigate_main_frame(dep, target_url + "#heading", response=final_response)
            navigate_main_frame(dep, "https://example.test/history-alias")

            iframe_response = MagicMock(status=HTTPStatus.FORBIDDEN)
            iframe_response.request.is_navigation_request.return_value = True
            emit_page_event(dep, "response", iframe_response)

            asset_response = MagicMock(status=HTTPStatus.NOT_FOUND)
            asset_response.request.is_navigation_request.return_value = False
            asset_response.request.frame = dep.page.main_frame
            emit_page_event(dep, "response", asset_response)

    dep.page.wait_for_load_state.side_effect = redirect_while_idling

    response = await read_item(LinkRequest(url="https://example.test/login"), dep)

    assert response.solution.response == "<html><title>Article</title></html>"
    assert response.solution.status == HTTPStatus.GONE
    assert response.solution.headers["x-document"] == "article"
    assert response.solution.url == "https://example.test/history-alias"
    assert dep.page.remove_listener.call_args_list == dep.page.on.call_args_list
    events = frame_events(dep)
    assert events.remove_listener.call_args_list == events.on.call_args_list


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body_kind", ["pdf", "invalid", "unavailable", "stalled", "expired"]
)
async def test_pdf_reached_after_html_navigation_uses_its_committed_response(
    body_kind: str,
):
    """A newly reached PDF uses the committed body or falls back to viewer HTML."""
    dep = fake_dep()
    pdf_url = "https://example.test/one-time.pdf"
    pdf_bytes = b"%PDF-1.7\noriginal bytes"
    viewer_html = "<html><title>PDF viewer</title></html>"
    pdf_response = mock_document_response(dep, pdf_url, HTTPStatus.OK)
    pdf_response.headers["content-type"] = "application/pdf"
    pdf_response.body = AsyncMock(return_value=pdf_bytes)

    async def stall_body() -> None:
        await asyncio.Event().wait()

    if body_kind == "invalid":
        pdf_response.body.return_value = b"<html>Not PDF bytes</html>"
    elif body_kind == "unavailable":
        pdf_response.body.side_effect = PlaywrightError("Response body unavailable")
    elif body_kind == "stalled":
        pdf_response.body.side_effect = stall_body

    def redirect_to_pdf(state: str, **_kwargs: object) -> None:
        if state == "networkidle":
            emit_page_event(dep, "response", pdf_response)
            navigate_main_frame(dep, pdf_url, response=pdf_response)
            dep.page.content.return_value = viewer_html

    dep.page.wait_for_load_state.side_effect = redirect_to_pdf
    request = LinkRequest(url=dep.page.url)
    budget = 0 if body_kind == "expired" else 0.01

    with patch.object(TimeoutTimer, "remaining", return_value=budget):
        async with asyncio.timeout(1):
            response = await read_item(request, dep)

    assert response.solution.status == HTTPStatus.OK
    assert response.solution.url == pdf_url
    dep.page.request.fetch.assert_not_awaited()
    if body_kind == "expired":
        pdf_response.body.assert_not_awaited()
    else:
        pdf_response.body.assert_awaited_once()
    if body_kind == "pdf":
        assert response.solution.content_type == "application/pdf"
        assert base64.b64decode(response.solution.response) == pdf_bytes
    else:
        assert response.solution.content_type == "text/html"
        assert response.solution.response == viewer_html


@pytest.mark.asyncio
async def test_pdf_returned_by_goto_preserves_the_existing_fetch():
    """A PDF returned by goto, including after HTTP redirects, still uses the fetch."""
    dep = fake_dep()
    dep.page.url = "https://example.test/manual.pdf"
    goto_response = dep.page.goto.return_value
    goto_response.headers["content-type"] = "application/pdf"
    goto_response.body = AsyncMock()
    pdf_bytes = b"%PDF-1.7\nrefetched bytes"
    dep.page.request.fetch.return_value.body = AsyncMock(return_value=pdf_bytes)

    response = await read_item(LinkRequest(url="https://example.test/redirect"), dep)

    dep.page.request.fetch.assert_awaited_once_with(dep.page.url)
    goto_response.body.assert_not_awaited()
    assert response.solution.content_type == "application/pdf"
    assert base64.b64decode(response.solution.response) == pdf_bytes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pending_status", "move_history"),
    [(HTTPStatus.SERVICE_UNAVAILABLE, False), (HTTPStatus.ACCEPTED, True)],
)
async def test_uncommitted_main_frame_response_keeps_the_current_document_status(
    pending_status: HTTPStatus, *, move_history: bool
):
    """A response alone can belong to a pending navigation or a download."""
    dep = fake_dep()
    initial_url = dep.page.url
    initial_response = mock_document_response(dep, initial_url, HTTPStatus.OK)
    initial_response.headers["x-document"] = "login"
    pending_response = mock_document_response(
        dep, "https://example.test/download", pending_status
    )
    pending_response.headers["content-disposition"] = "attachment"

    def goto(*_args: object, **_kwargs: object) -> MagicMock:
        emit_page_event(dep, "response", initial_response)
        navigate_main_frame(dep, initial_url, response=initial_response)
        return initial_response

    def respond_without_committing(state: str, **_kwargs: object) -> None:
        if state == "networkidle":
            emit_page_event(dep, "response", pending_response)
            if move_history:
                navigate_main_frame(dep, pending_response.url)

    dep.page.goto.side_effect = goto
    dep.page.wait_for_load_state.side_effect = respond_without_committing

    response = await read_item(LinkRequest(url=initial_url), dep)

    assert response.solution.status == HTTPStatus.OK
    assert response.solution.headers["x-document"] == "login"
    assert response.solution.url == (
        pending_response.url if move_history else initial_url
    )
    assert response.solution.response == "<html><title>Login</title></html>"


@pytest.mark.asyncio
async def test_new_document_without_an_http_request_does_not_inherit_previous_status():
    """A blob document has no HTTP status even after an HTTP document loaded."""
    dep = fake_dep()
    initial_url = dep.page.url
    initial_response = mock_document_response(dep, initial_url, HTTPStatus.OK)

    def goto(*_args: object, **_kwargs: object) -> MagicMock:
        emit_page_event(dep, "response", initial_response)
        navigate_main_frame(dep, initial_url, response=initial_response)
        return initial_response

    def navigate_to_blob(state: str, **_kwargs: object) -> None:
        if state == "networkidle":
            navigate_main_frame(
                dep, "blob:https://example.test/1234", new_document=True
            )

    dep.page.goto.side_effect = goto
    dep.page.wait_for_load_state.side_effect = navigate_to_blob

    with pytest.raises(HTTPException) as exc:
        await read_item(LinkRequest(url=initial_url), dep)

    assert exc.value.status_code == HTTPStatus.BAD_GATEWAY
    assert exc.value.detail == "The target did not return an HTTP response"


@pytest.mark.asyncio
async def test_missing_navigation_event_hook_returns_502():
    """An incompatible browser cannot silently misreport document status."""
    dep = fake_dep()
    dep.page.main_frame = MagicMock(_impl_obj=SimpleNamespace())

    with pytest.raises(HTTPException) as exc:
        await read_item(LinkRequest(url=dep.page.url), dep)

    assert exc.value.status_code == HTTPStatus.BAD_GATEWAY
    dep.page.goto.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("commit_during", ["cookies", "content"])
async def test_same_url_commit_during_response_assembly_retries(commit_during: str):
    """A reload can change the document and response while keeping the same URL."""
    dep = fake_dep()
    url = dep.page.url
    next_response = mock_document_response(dep, url, HTTPStatus.SERVICE_UNAVAILABLE)
    next_response.headers["x-document"] = "unavailable"
    next_body = "<html><title>Service unavailable</title></html>"

    def read_cookies(_urls: list[str]) -> list:
        if commit_during == "cookies" and dep.context.cookies.await_count == 1:
            emit_page_event(dep, "response", next_response)
            navigate_main_frame(dep, url, response=next_response)
        return []

    def read_content() -> str:
        if commit_during == "content" and dep.page.content.await_count == 1:
            emit_page_event(dep, "response", next_response)
            navigate_main_frame(dep, url, response=next_response)
        return next_body

    dep.context.cookies.side_effect = read_cookies
    dep.page.content.side_effect = read_content

    response = await read_item(LinkRequest(url=url), dep)

    assert response.solution.status == HTTPStatus.SERVICE_UNAVAILABLE
    assert response.solution.headers["x-document"] == "unavailable"
    assert response.solution.url == url
    assert response.solution.response == next_body
    assert dep.context.cookies.await_args_list == [call([url]), call([url])]


@pytest.mark.asyncio
async def test_response_snapshot_does_not_retry_after_the_deadline():
    """A navigation during response assembly cannot extend the request timer."""
    dep = fake_dep()
    url = dep.page.url
    next_response = mock_document_response(dep, url, HTTPStatus.SERVICE_UNAVAILABLE)

    def read_cookies(_urls: list[str]) -> list:
        emit_page_event(dep, "response", next_response)
        navigate_main_frame(dep, url, response=next_response)
        return []

    dep.context.cookies.side_effect = read_cookies

    with pytest.raises(HTTPException) as exc:
        await read_item(LinkRequest(url=url, max_timeout=0), dep)

    assert exc.value.status_code == HTTPStatus.REQUEST_TIMEOUT
    dep.context.cookies.assert_awaited_once()


@pytest.mark.asyncio
async def test_domcontentloaded_timeout_returns_408():
    """Fatal timeouts during initial page load still return a controlled 408."""
    with pytest.raises(HTTPException) as exc:
        await read_item(
            LinkRequest(url="https://example.test/login"),
            fake_dep(fail_states={"domcontentloaded"}),
        )

    assert exc.value.status_code == HTTPStatus.REQUEST_TIMEOUT


@pytest.mark.asyncio
@pytest.mark.parametrize("error", ["NS_ERROR_UNKNOWN_HOST", "NS_BINDING_ABORTED"])
async def test_unreachable_host_is_a_502_not_a_500(error: str):
    """An upstream we cannot reach is a gateway failure, never a Byparr crash."""
    dep = fake_dep()
    dep.page.goto.side_effect = PlaywrightError(f"Page.goto: {error}")

    with pytest.raises(HTTPException) as exc:
        await read_item(LinkRequest(url="https://nope.invalid/"), dep)

    assert exc.value.status_code == HTTPStatus.BAD_GATEWAY
    assert dep.page.remove_listener.call_args_list == dep.page.on.call_args_list
    events = frame_events(dep)
    assert events.remove_listener.call_args_list == events.on.call_args_list


@pytest.mark.parametrize(
    "target_status",
    [
        HTTPStatus.OK,
        HTTPStatus.BAD_REQUEST,
        HTTPStatus.NOT_FOUND,
        HTTPStatus.SERVICE_UNAVAILABLE,
    ],
)
def test_solution_status_matches_target_status(target_status: HTTPStatus):
    """A target HTTP error still yields the page and its original status."""
    dep = fake_dep()
    dep.page.goto.return_value.status = target_status

    with patch.dict(app.dependency_overrides, {get_browser: lambda: dep}):
        response = client.post("/v1", json={"url": "https://example.test/login"})

    assert response.status_code == HTTPStatus.OK
    result = response.json()
    assert result["status"] == "ok"
    assert result["solution"]["status"] == target_status
    assert result["solution"]["response"] == "<html><title>Login</title></html>"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target_status", [HTTPStatus.NO_CONTENT, HTTPStatus.RESET_CONTENT]
)
async def test_http_no_content_is_returned_after_firefox_aborts_navigation(
    target_status: HTTPStatus,
):
    """An aborted document load can still have a successful HTTP response."""
    dep = fake_dep()
    dep.page.url = "about:blank"
    target_response = dep.page.goto.return_value
    target_response.url = "https://example.test/no-content"
    target_response.status = target_status
    target_response.headers = {"x-document": "empty"}
    target_response.request.is_navigation_request.return_value = True
    target_response.request.frame = dep.page.main_frame

    def abort_navigation(*_args: object, **_kwargs: object) -> None:
        emit_page_event(dep, "response", target_response)
        message = "Page.goto: NS_BINDING_ABORTED"
        raise PlaywrightError(message)

    dep.page.goto.side_effect = abort_navigation

    response = await read_item(LinkRequest(url="https://example.test/login"), dep)

    assert response.status == "ok"
    assert response.solution.status == target_status
    assert response.solution.url == target_response.url
    assert response.solution.headers == {"x-document": "empty"}
    assert response.solution.response == ""
    dep.context.cookies.assert_awaited_once_with(
        ["https://example.test/login", target_response.url]
    )
    dep.page.content.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_http_response_is_a_502():
    """Avoid claiming the target returned 200 when no HTTP response exists."""
    dep = fake_dep()
    dep.page.goto.return_value = None

    with pytest.raises(HTTPException) as exc:
        await read_item(LinkRequest(url="https://example.test/login"), dep)

    assert exc.value.status_code == HTTPStatus.BAD_GATEWAY


@pytest.mark.asyncio
async def test_health_check_uses_the_byparr_result():
    """The health probe still checks that Byparr can complete a request."""
    dep = fake_dep()
    dep.page.goto.return_value.status = HTTPStatus.FORBIDDEN

    response = await health_check(dep)

    assert response.user_agent == "UnitTestBrowser/1.0"


def test_exhausted_budget_never_disables_playwright_timeouts():
    """Playwright reads timeout=0 as no timeout at all, so the floor must hold."""
    spent = TimeoutTimer(duration=0)

    assert spent.remaining() == 0
    assert remaining_ms(spent) > 0


@pytest.mark.asyncio
async def test_missing_user_agent_header_is_not_a_500():
    """A request without a user-agent header degrades to empty, never a 500 (#394)."""
    response = await read_item(
        LinkRequest(url="https://example.test/login"),
        fake_dep(user_agent=None),
    )

    assert response.status == "ok"
    assert response.solution.user_agent == ""


@pytest.mark.asyncio
async def test_checkbox_is_clicked_while_the_challenge_is_up():
    """A measurable widget gets a humanised press, not a raw synthetic click."""
    dep = fake_dep(
        challenged=True,
        marker_counts=[1, 1, 0],
        widget_box={"x": 100.0, "y": 200.0, "width": 300.0, "height": 60.0},
    )

    response = await read_item(
        LinkRequest(url="https://example.test/login", max_timeout=5), dep
    )

    assert response.status == "ok"
    dep.page.mouse.move.assert_awaited_once_with(125.0, 230.0)
    dep.page.mouse.down.assert_awaited_once()
    dep.page.mouse.up.assert_awaited_once()


@pytest.mark.asyncio
async def test_challenge_that_clears_on_its_own_is_never_clicked():
    """A challenge is over when its markup goes, and until then we keep our hands off."""
    dep = fake_dep(
        challenged=True,
        marker_counts=[1, 0],
        widget_box={"x": 100.0, "y": 200.0, "width": 300.0, "height": 60.0},
    )

    response = await read_item(
        LinkRequest(url="https://example.test/login", max_timeout=5), dep
    )

    assert response.status == "ok"
    dep.page.mouse.down.assert_not_awaited()


@pytest.mark.asyncio
async def test_slow_widget_read_does_not_abort_the_solve():
    """One widget read outlasting its short timeout is retried, never a 500 (#419)."""
    dep = fake_dep(
        challenged=True,
        marker_counts=[1, 1, 1, 0],
        widget_error=PlaywrightTimeoutError(
            "Locator.bounding_box: Timeout 1000ms exceeded."
        ),
    )

    response = await read_item(
        LinkRequest(url="https://example.test/login", max_timeout=5), dep
    )

    assert response.status == "ok"
    dep.page.mouse.down.assert_not_awaited()


@pytest.mark.asyncio
async def test_challenge_that_never_clears_returns_408():
    """A challenge still up when the budget runs out is a timeout, not a 500."""
    dep = fake_dep(challenged=True, marker_counts=[1])

    with pytest.raises(HTTPException) as exc:
        await read_item(
            LinkRequest(url="https://example.test/login", max_timeout=2), dep
        )

    assert exc.value.status_code == HTTPStatus.REQUEST_TIMEOUT


@pytest.mark.asyncio
async def test_marker_vanishing_mid_navigation_is_not_a_solved_challenge():
    """The marker drops out between challenge rounds; one clear read proves nothing."""
    dep = fake_dep(challenged=True, marker_counts=[1, 0, 1])

    with pytest.raises(HTTPException) as exc:
        await read_item(
            LinkRequest(url="https://example.test/login", max_timeout=2), dep
        )

    assert exc.value.status_code == HTTPStatus.REQUEST_TIMEOUT
