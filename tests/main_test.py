import base64
import html
import json
import re
import threading
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from json import JSONDecodeError
from unittest.mock import AsyncMock, MagicMock, call, patch

import httpx2
import pytest
from fastapi import HTTPException
from invisible_playwright.async_api import Error as PlaywrightError
from invisible_playwright.async_api import TimeoutError as PlaywrightTimeoutError
from pydantic import ValidationError
from starlette.testclient import TestClient

from main import app
from src.challenge import CF_INTERSTITIAL_INDICATORS_SELECTORS
from src.endpoints import TURNSTILE_WAIT, read_item
from src.models import LinkRequest
from src.utils import BrowserDepClass, TimeoutTimer, remaining_ms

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
@pytest.mark.external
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


@pytest.mark.external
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


@pytest.mark.external
def test_health_check():
    """
    Tests the health check endpoint.

    This test ensures that the health check
    endpoint returns HTTPStatus.OK.
    """
    response = client.get("/health")
    assert response.status_code == HTTPStatus.OK


@pytest.mark.external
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
            dep.page.content.return_value = "<html><title>Article</title></html>"

    dep.page.wait_for_load_state.side_effect = redirect_while_idling

    response = await read_item(LinkRequest(url="https://example.test/login"), dep)

    assert response.solution.response == "<html><title>Article</title></html>"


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
async def test_oneshot_ops_honor_the_callers_deadline():
    """A spent maxTimeout raises 408 without running wait_for or evaluate."""
    dep = fake_dep()
    dep.page.wait_for_function = AsyncMock(return_value=None)
    dep.page.evaluate = AsyncMock(return_value=None)

    with (
        patch("src.endpoints.remaining_ms", return_value=0),
        patch("src.endpoints.expired_ms", return_value=True),
        pytest.raises(HTTPException) as exc,
    ):
        await read_item(
            LinkRequest(
                url="https://example.test/login",
                maxTimeout=60000,
                wait_for="() => true",
                evaluate="() => 1",
            ),
            dep,
        )

    assert exc.value.status_code == HTTPStatus.REQUEST_TIMEOUT
    dep.page.wait_for_function.assert_not_awaited()
    dep.page.evaluate.assert_not_awaited()


@pytest.mark.asyncio
async def test_unreachable_host_is_a_502_not_a_500():
    """An upstream we cannot reach is a gateway failure, never a Byparr crash."""
    dep = fake_dep()
    dep.page.goto.side_effect = PlaywrightError("Page.goto: NS_ERROR_UNKNOWN_HOST")

    with pytest.raises(HTTPException) as exc:
        await read_item(LinkRequest(url="https://nope.invalid/"), dep)

    assert exc.value.status_code == HTTPStatus.BAD_GATEWAY


@pytest.mark.asyncio
async def test_successful_fetch_preserves_target_status():
    """A successful fetch does not imply an HTTP 200 from the target."""
    dep = fake_dep()
    dep.page.goto.return_value = MagicMock(
        status=HTTPStatus.FORBIDDEN,
        headers={"content-type": "text/html"},
        request=MagicMock(headers={"user-agent": "UnitTestBrowser/1.0"}),
    )

    response = await read_item(LinkRequest(url="https://example.test/login"), dep)

    assert response.status == "ok"
    assert response.solution.status == HTTPStatus.FORBIDDEN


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


@pytest.mark.parametrize(
    ("payload", "expected_cmd", "expected_post_data"),
    [
        ({"cmd": "request.post", "postData": "a=1&b=2"}, "request.post", "a=1&b=2"),
        ({"cmd": "request.post", "post_data": "a=1&b=2"}, "request.post", "a=1&b=2"),
        ({"cmd": "request.post", "postData": ""}, "request.post", ""),
        ({"cmd": "request.post"}, "request.post", None),
        ({"cmd": "request.get", "postData": None}, "request.get", None),
        ({"cmd": "request.get", "postData": ""}, "request.get", ""),
    ],
)
def test_request_post_model_validation(
    payload: dict[str, object],
    expected_cmd: str,
    expected_post_data: str | None,
):
    """LinkRequest must accept request.post and postData/post_data aliases."""
    request = LinkRequest(url="https://example.test/post", **payload)  # type: ignore[arg-type]
    assert request.cmd == expected_cmd
    assert request.post_data == expected_post_data


@pytest.mark.parametrize(
    "payload",
    [
        {"cmd": "request.put", "url": "https://example.test"},
        {"cmd": "sessions.list", "url": "https://example.test"},
        {"cmd": "request.get", "url": "https://example.test", "postData": "a=1"},
        {"url": "https://example.test", "postData": "a=1"},
        {"url": "https://example.test", "maxTimeout": 0},
    ],
)
def test_invalid_cmd_or_get_post_data_rejected_with_422(payload: dict[str, object]):
    """Invalid cmd, nonempty postData on GET, or bad maxTimeout returns 422."""
    with pytest.raises(ValidationError):
        LinkRequest.model_validate(payload)
    assert client.post("/v1", json=payload).status_code == HTTPStatus.UNPROCESSABLE_ENTITY


def test_v1_malformed_json_returns_422():
    """Malformed JSON on POST /v1 is a 422, not a 500, before any transport starts."""
    response = client.post(
        "/v1",
        content=b"{not-json",
        headers={"content-type": "application/json"},
    )
    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


class _RouteHarness:
    """Simulate Playwright's LIFO page.route / unroute / fallback chain."""

    def __init__(self, dep: BrowserDepClass) -> None:
        self.dep = dep
        self.handlers: list[tuple[str, Callable[[MagicMock], Awaitable[None]]]] = []
        self.unrouted: list[tuple[str, object]] = []
        self.outcomes: list[tuple[str, dict[str, object]]] = []

        async def route_fn(
            pattern: str, handler: Callable[[MagicMock], Awaitable[None]]
        ) -> None:
            self.handlers.insert(0, (pattern, handler))

        async def unroute_fn(pattern: str, handler: object = None) -> None:
            self.unrouted.append((pattern, handler))
            self.handlers = [
                item
                for item in self.handlers
                if not (item[0] == pattern and (handler is None or item[1] == handler))
            ]

        dep.page.route = AsyncMock(side_effect=route_fn)
        dep.page.unroute = AsyncMock(side_effect=unroute_fn)

    async def dispatch(
        self,
        url: str,
        *,
        resource_type: str = "document",
        is_navigation: bool = True,
        frame: object | None = None,
        headers: dict[str, str] | None = None,
    ) -> str:
        """Dispatch a synthetic request through active LIFO handlers."""
        request_mock = MagicMock()
        request_mock.url = url
        request_mock.resource_type = resource_type
        request_mock.is_navigation_request = MagicMock(return_value=is_navigation)
        request_mock.frame = self.dep.page.main_frame if frame is None else frame
        request_mock.headers = (
            {"user-agent": "UnitTestBrowser/1.0"} if headers is None else headers
        )

        active = list(self.handlers)
        for index, (_pattern, handler) in enumerate(active):
            terminal: str | None = None
            fell_back = False

            async def continue_(**kwargs: object) -> None:
                nonlocal terminal
                terminal = "continue"
                self.outcomes.append(("continue", kwargs))

            async def abort(*args: object) -> None:
                nonlocal terminal
                terminal = "abort"
                self.outcomes.append(("abort", {"args": args}))

            async def fallback(**kwargs: object) -> None:
                nonlocal fell_back
                fell_back = True
                if kwargs:
                    self.outcomes.append(("fallback_overrides", kwargs))

            route = MagicMock()
            route.request = request_mock
            route.continue_ = AsyncMock(side_effect=continue_)
            route.abort = AsyncMock(side_effect=abort)
            route.fallback = AsyncMock(side_effect=fallback)

            await handler(route)
            if terminal is not None:
                return terminal
            if not fell_back and index == len(active) - 1:
                break
        self.outcomes.append(("network", {"url": url}))
        return "network"


@pytest.mark.asyncio
async def test_request_post_rewrites_only_initial_main_frame_navigation():
    """request.post rewrites the initial main-frame navigation once and unroutes."""
    dep = fake_dep()
    harness = _RouteHarness(dep)
    original_goto = dep.page.goto.return_value

    async def simulate_goto(url: str, **_kwargs: object) -> object:
        await harness.dispatch(
            url,
            headers={
                "User-Agent": "UnitTestBrowser/1.0",
                "Content-Type": "text/plain",
                "Content-Length": "99",
            },
        )
        # Non-navigation, iframe navigation, and subsequent redirects must fall back.
        await harness.dispatch(
            f"{url}/app.js", resource_type="script", is_navigation=False
        )
        await harness.dispatch(f"{url}/frame", frame=MagicMock(), is_navigation=True)
        await harness.dispatch(f"{url}/after-redirect", is_navigation=True)
        return original_goto

    dep.page.goto = AsyncMock(side_effect=simulate_goto)

    response = await read_item(
        LinkRequest(
            cmd="request.post",
            url="https://example.test/post",
            postData="a=1&b=2",
        ),
        dep,
    )

    assert response.status == "ok"
    assert harness.outcomes == [
        (
            "continue",
            {
                "method": "POST",
                "post_data": "a=1&b=2",
                "headers": {
                    "User-Agent": "UnitTestBrowser/1.0",
                    "content-type": "application/x-www-form-urlencoded",
                },
            },
        ),
        ("network", {"url": "https://example.test/post/app.js"}),
        ("network", {"url": "https://example.test/post/frame"}),
        ("network", {"url": "https://example.test/post/after-redirect"}),
    ]
    dep.page.unroute.assert_awaited_once()
    assert harness.handlers == []


@pytest.mark.asyncio
@pytest.mark.parametrize("post_data", ["", None])
async def test_request_post_allows_empty_or_omitted_post_data(post_data: str | None):
    """Empty or omitted postData still submits an HTTP POST with empty body."""
    dep = fake_dep()
    harness = _RouteHarness(dep)
    original_goto = dep.page.goto.return_value

    async def simulate_goto(url: str, **_kwargs: object) -> object:
        await harness.dispatch(url)
        return original_goto

    dep.page.goto = AsyncMock(side_effect=simulate_goto)

    await read_item(
        LinkRequest(
            cmd="request.post",
            url="https://example.test/post",
            post_data=post_data,
        ),
        dep,
    )

    assert harness.outcomes[0] == (
        "continue",
        {
            "method": "POST",
            "post_data": "",
            "headers": {
                "user-agent": "UnitTestBrowser/1.0",
                "content-type": "application/x-www-form-urlencoded",
            },
        },
    )


@pytest.mark.asyncio
async def test_request_post_composes_with_block_media_routes():
    """POST interceptor and block_media_route cooperate cleanly via route.fallback()."""
    dep = fake_dep()
    harness = _RouteHarness(dep)
    original_goto = dep.page.goto.return_value

    async def simulate_goto(url: str, **_kwargs: object) -> object:
        assert await harness.dispatch(url) == "continue"
        assert (
            await harness.dispatch(
                f"{url}/img.png", resource_type="image", is_navigation=False
            )
            == "abort"
        )
        assert (
            await harness.dispatch(
                f"{url}/data.json", resource_type="fetch", is_navigation=False
            )
            == "network"
        )
        return original_goto

    dep.page.goto = AsyncMock(side_effect=simulate_goto)

    response = await read_item(
        LinkRequest(
            cmd="request.post",
            url="https://example.test/post",
            postData="a=1&b=2",
            blockMedia=True,
        ),
        dep,
    )

    assert response.status == "ok"
    assert harness.outcomes[0][0] == "continue"
    assert harness.outcomes[1][0] == "abort"
    assert harness.outcomes[2] == ("network", {"url": "https://example.test/post/data.json"})
    # Only the one-shot POST route is unrouted; block_media stays registered.
    assert len(harness.handlers) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected_status"),
    [
        (PlaywrightTimeoutError("timed out"), HTTPStatus.REQUEST_TIMEOUT),
        (PlaywrightError("NS_ERROR_UNKNOWN_HOST"), HTTPStatus.BAD_GATEWAY),
    ],
)
async def test_request_post_unroutes_when_goto_fails(
    error: Exception,
    expected_status: HTTPStatus,
):
    """The one-shot POST route must be unrouted even when page.goto fails."""
    dep = fake_dep()
    harness = _RouteHarness(dep)
    dep.page.goto = AsyncMock(side_effect=error)

    with pytest.raises(HTTPException) as exc:
        await read_item(
            LinkRequest(
                cmd="request.post",
                url="https://example.test/post",
                postData="a=1&b=2",
            ),
            dep,
        )

    assert exc.value.status_code == expected_status
    dep.page.unroute.assert_awaited_once()
    assert harness.handlers == []


@pytest.mark.asyncio
async def test_request_get_does_not_install_post_route():
    """request.get without block_media does not register or remove routes."""
    dep = fake_dep()
    response = await read_item(LinkRequest(url="https://example.test/get"), dep)

    assert response.status == "ok"
    dep.page.route.assert_not_called()
    dep.page.unroute.assert_not_called()


@dataclass
class _CapturedRequest:
    method: str
    path: str
    headers: dict[str, str]
    body: bytes


@dataclass
class _LocalPostTarget:
    base_url: str
    requests: list[_CapturedRequest] = field(default_factory=list)


@contextmanager
def _local_post_server() -> Iterator[_LocalPostTarget]:
    """Run an in-process HTTP server recording methods, headers, and raw bodies."""
    target = _LocalPostTarget(base_url="")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def _record(self) -> _CapturedRequest:
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length) if length > 0 else b""
            captured = _CapturedRequest(
                method=self.command,
                path=self.path,
                headers={k.lower(): v for k, v in self.headers.items()},
                body=body,
            )
            target.requests.append(captured)
            return captured

        def do_GET(self) -> None:
            self._record()
            if self.path == "/pixel.png":
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "image/png")
                self.end_headers()
                return
            self.send_response(HTTPStatus.METHOD_NOT_ALLOWED)
            self.end_headers()

        def do_POST(self) -> None:
            captured = self._record()
            if self.path == "/redirect-307":
                # 307/308 preserve the method; the browser re-POSTs the target.
                self.send_response(HTTPStatus.TEMPORARY_REDIRECT)
                self.send_header("Location", "/post")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path == "/html-with-image":
                body = (
                    f"<html><body><p>{html.escape(captured.body.decode())}</p>"
                    '<img src="/pixel.png" alt="pixel" /></body></html>'
                ).encode()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            payload = json.dumps(
                {
                    "method": captured.method,
                    "contentType": captured.headers.get("content-type", ""),
                    "rawBody": captured.body.decode("utf-8"),
                }
            ).encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    host, port = server.server_address
    target.base_url = f"http://{host}:{port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield target
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _extract_json_from_solution(solution_response: str) -> dict[str, object]:
    """Parse JSON returned directly or wrapped in Firefox's <pre> view."""
    match = re.search(r"<pre[^>]*>(.*)</pre>", solution_response, re.DOTALL)
    raw = html.unescape(match.group(1)) if match else solution_response
    return json.loads(raw)


@pytest.mark.parametrize(
    "payload_data",
    ["a=1&b=2", "a=1&a=2&q=hello%20world&plus=a%2Bb&empty=", "", None],
)
def test_real_browser_request_post_against_local_server(payload_data: str | None):
    """Real InvisiblePlaywright sends POST with exact body and form Content-Type."""
    with _local_post_server() as target:
        request_body: dict[str, object] = {
            "cmd": "request.post",
            "url": f"{target.base_url}/post",
            "maxTimeout": 60000,
        }
        if payload_data is not None:
            request_body["postData"] = payload_data

        response = client.post("/v1", json=request_body)

    assert response.status_code == HTTPStatus.OK
    post_requests = [req for req in target.requests if req.path == "/post"]
    assert len(post_requests) == 1
    assert all(req.method == "GET" for req in target.requests if req.path == "/favicon.ico")
    recorded = post_requests[0]
    assert recorded.method == "POST"
    assert recorded.headers.get("content-type", "").startswith(
        "application/x-www-form-urlencoded"
    )
    expected_body = (payload_data or "").encode("utf-8")
    assert recorded.body == expected_body

    echoed = _extract_json_from_solution(response.json()["solution"]["response"])
    assert echoed["method"] == "POST"
    assert echoed["rawBody"] == (payload_data or "")


@pytest.mark.external
def test_real_browser_request_post_307_reposts_with_empty_body():
    """Firefox keeps the method on 307 and re-POSTs the target with an empty body."""
    with _local_post_server() as target:
        response = client.post(
            "/v1",
            json={
                "cmd": "request.post",
                "url": f"{target.base_url}/redirect-307",
                "postData": "tag=a",
                "maxTimeout": 60000,
            },
        )

    posts = [req for req in target.requests if req.method == "POST"]
    assert [req.path for req in posts] == ["/redirect-307", "/post"]
    assert posts[0].body == b"tag=a"
    assert posts[1].body == b""  # the redirect replay drops the form payload
    assert response.status_code == HTTPStatus.OK
    assert response.json()["solution"]["url"].endswith("/post")


def test_real_browser_request_post_with_block_media_against_local_server():
    """Real InvisiblePlaywright POST works alongside blockMedia=True."""
    with _local_post_server() as target:
        response = client.post(
            "/v1",
            json={
                "cmd": "request.post",
                "url": f"{target.base_url}/html-with-image",
                "postData": "a=1&b=2",
                "blockMedia": True,
                "maxTimeout": 60000,
            },
        )

    assert response.status_code == HTTPStatus.OK
    non_favicon = [req for req in target.requests if req.path != "/favicon.ico"]
    assert [req.path for req in non_favicon] == ["/html-with-image"]
    assert non_favicon[0].method == "POST"
    assert non_favicon[0].body == b"a=1&b=2"
    assert "a=1&amp;b=2" in response.json()["solution"]["response"]


@pytest.mark.asyncio
async def test_wait_for_and_evaluate_run_after_solve():
    """The default Turnstile wait applies, the token is read for the caller and the result lands in solution.evaluated."""
    dep = fake_dep()
    dep.page.wait_for_function = AsyncMock(return_value=None)
    dep.page.evaluate = AsyncMock(side_effect=["tok-123", {"cod": 1}])

    response = await read_item(
        LinkRequest(url="https://example.test/form", evaluate="async ({args}) => args[0]", args=["CBF268"]),
        dep,
    )

    assert response.status == "ok"
    assert response.solution.evaluated == {"cod": 1}
    dep.page.wait_for_function.assert_awaited_once_with(
        TURNSTILE_WAIT, timeout=dep.page.wait_for_function.await_args.kwargs["timeout"]
    )
    assert dep.page.evaluate.await_args_list == [
        call(
            "() => document.querySelector('[name=cf-turnstile-response]')?.value ?? null"
        ),
        call(
            "async ({args}) => args[0]", {"turnstile": "tok-123", "args": ["CBF268"]}
        ),
    ]


@pytest.mark.asyncio
async def test_custom_wait_for_skips_default():
    """An explicit wait_for is honored verbatim; with no wait_for and no evaluate there are no waits."""
    dep = fake_dep()
    dep.page.wait_for_function = AsyncMock(return_value=None)

    await read_item(LinkRequest(url="https://example.test/a", wait_for="() => true"), dep)
    dep.page.wait_for_function.assert_awaited_once_with("() => true", timeout=dep.page.wait_for_function.await_args.kwargs["timeout"])
    dep.page.evaluate.assert_not_awaited()

    dep2 = fake_dep()
    await read_item(LinkRequest(url="https://example.test/b"), dep2)
    dep2.page.wait_for_function.assert_not_called()


@pytest.mark.asyncio
async def test_wait_for_timeout_is_a_408():
    """A wait_for that never passes hits the same 408 path as a load timeout."""
    dep = fake_dep()
    dep.page.wait_for_function = AsyncMock(side_effect=PlaywrightTimeoutError("no token"))

    with pytest.raises(HTTPException) as exc:
        await read_item(
            LinkRequest(url="https://example.test/form", wait_for="() => false"),
            dep,
        )
    assert exc.value.status_code == HTTPStatus.REQUEST_TIMEOUT


def test_wait_for_and_evaluate_size_limits():
    """Oversized wait_for or evaluate bodies are rejected at validation."""
    with pytest.raises(ValidationError):
        LinkRequest(url="https://example.test", wait_for="x" * 8193)
    with pytest.raises(ValidationError):
        LinkRequest(url="https://example.test", evaluate="x" * 65537)


def test_ws_endpoint_route_disabled_and_lazy():
    """/ws_endpoint is 503 when disabled, and launches on demand when allowed."""
    assert client.get("/ws_endpoint").status_code == HTTPStatus.SERVICE_UNAVAILABLE

    from types import SimpleNamespace

    fake = SimpleNamespace(ws_endpoint="ws://127.0.0.1:1/x")

    def fake_start(target_app):
        target_app.state.ws_server = fake
        return fake

    with (
        patch("src.endpoints.BROWSER_WS_HOST", "127.0.0.1"),
        patch("src.ws.start_ws_server", side_effect=fake_start) as start,
    ):
        response = client.get("/ws_endpoint")
        assert response.status_code == HTTPStatus.OK
        assert response.json() == {"wsEndpoint": "ws://127.0.0.1:1/x"}
        start.assert_called_once_with(app)

        # A second call reuses the running server instead of launching again.
        with patch("src.ws.start_ws_server") as start2:
            assert client.get("/ws_endpoint").json() == {"wsEndpoint": "ws://127.0.0.1:1/x"}
        start2.assert_not_called()

    task = getattr(app.state, "ws_idle_task", None)
    if task is not None:
        task.cancel()
        del app.state.ws_idle_task
    del app.state.ws_server
