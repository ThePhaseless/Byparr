"""Persistent JS sessions API mounted at /js, reusing Byparr's get_browser().

Security boundary: this is a private, trusted-operator API.  ``evaluate`` runs
arbitrary JavaScript inside the browser; it is not a sandbox and must never be
exposed to untrusted callers.  Run exactly one worker: sessions are
process-local.

Environment: COMPANION_SESSION_TTL (1..86400 seconds),
COMPANION_MAX_SESSIONS (1..16); legacy names kept from the companion this replaces.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import secrets
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from time import monotonic
from typing import Any, AsyncGenerator, Callable
from urllib.parse import urlsplit

from fastapi import APIRouter, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

MAX_BODY = 128 * 1024
MAX_RESULT = 1024 * 1024
MAX_URL = 2048
MAX_PROXY = 2048
MAX_WAIT_FOR = 8 * 1024
MAX_SCRIPT = 64 * 1024
MAX_ARG = 64 * 1024
DEFAULT_TTL = 300.0
DEFAULT_MAX_SESSIONS = 2
TTL_MIN, TTL_MAX = 1.0, 86400.0
SESSIONS_MIN, SESSIONS_MAX = 1, 16
CLOSE_TIMEOUT = 10.0

BrowserFactory = Callable[[str | None], AsyncGenerator[Any, None]]


def _consume(future: asyncio.Future[Any]) -> None:
    """Retrieve an exception nobody may be waiting for."""
    if not future.cancelled():
        future.exception()


def _default_factory(proxy: str | None) -> AsyncGenerator[Any, None]:
    # Lazy import: tests and the API import path stay free of browser startup.
    from src.utils import get_browser, get_proxy_config

    return get_browser(get_proxy_config(x_proxy_server=proxy))


class _Gone(Exception):
    pass


class _TimedOut(Exception):
    pass


class _BrowserFailed(Exception):
    pass


class _AtCapacity(Exception):
    pass


def _is_timeout(exc: BaseException) -> bool:
    # Playwright's TimeoutError is not a subclass of the builtin; match its
    # public class name without importing playwright at module load.
    return type(exc).__name__ == "TimeoutError"


@dataclass(slots=True)
class _Eval:
    future: asyncio.Future[Any]
    script: str
    arg: Any
    timeout: float


class _Session:
    def __init__(
        self,
        factory: BrowserFactory,
        proxy: str | None,
        url: str,
        wait_for: str | None,
        timeout_ms: int,
        on_close: Callable[["_Session"], None],
    ) -> None:
        self.id = secrets.token_urlsafe(18)
        self._factory = factory
        self._proxy = proxy
        self._url = url
        self._wait_for = wait_for
        self._timeout_ms = timeout_ms
        self._create_timeout = timeout_ms / 1000.0
        self._on_close = on_close
        loop = asyncio.get_running_loop()
        self.ready: asyncio.Future[dict[str, str]] = loop.create_future()
        self.ready.add_done_callback(_consume)
        self.closed = asyncio.Event()
        self.last_used = monotonic()
        self._queue: asyncio.Queue[_Eval | None] = asyncio.Queue()
        self._inflight = 1
        self._task: asyncio.Task[None] | None = None
        self._op_task: asyncio.Task[Any] | None = None
        self._closing = False

    def start(self) -> None:
        self._task = asyncio.create_task(
            self._run(), name=f"js-session-{self.id}"
        )

    @property
    def idle(self) -> bool:
        return (
            self._inflight == 0
            and self._queue.empty()
            and not self.closed.is_set()
        )

    async def _load(self, page: Any) -> str:
        await page.goto(
            self._url, wait_until="domcontentloaded", timeout=self._timeout_ms
        )
        if self._wait_for is not None:
            await page.wait_for_function(self._wait_for, timeout=self._timeout_ms)
        return str(await page.title())

    async def _evaluate(self, page: Any, command: _Eval) -> Any:
        task = asyncio.create_task(page.evaluate(command.script, command.arg))
        self._op_task = task
        # Do not wait for cancellation: a runaway browser call may never cancel,
        # but the owner still has to close the whole session.
        done, _ = await asyncio.wait({task}, timeout=command.timeout)
        if not done:
            task.cancel()
            task.add_done_callback(_consume)
            self._op_task = None
            raise _TimedOut()
        self._op_task = None
        return task.result()

    async def _run(self) -> None:
        agen: AsyncGenerator[Any, None] | None = None
        current: _Eval | None = None
        terminal: Exception = _Gone()
        try:
            agen = self._factory(self._proxy)
            # asyncio.timeout cancels this owner task (not a child task), so the
            # async generator is still created, advanced and closed in one task.
            async with asyncio.timeout(self._create_timeout):
                dep = await agen.__anext__()
                title = await self._load(dep.page)
            self._inflight = 0
            self.last_used = monotonic()
            if not self.ready.done():
                self.ready.set_result({"url": self._url, "title": title})
            while True:
                command = await self._queue.get()
                if command is None:
                    break
                current = command
                self._inflight = 1
                self.last_used = monotonic()
                try:
                    result = await self._evaluate(dep.page, command)
                except _TimedOut as exc:
                    terminal = exc
                    break
                except asyncio.CancelledError:
                    terminal = _Gone()
                    raise
                except Exception as exc:
                    if _is_timeout(exc):
                        terminal = _TimedOut()
                        break
                    if not command.future.done():
                        command.future.set_exception(_BrowserFailed())
                    current = None
                else:
                    if not command.future.done():
                        command.future.set_result(result)
                    current = None
                finally:
                    self._inflight = 0
                    self.last_used = monotonic()
        except asyncio.CancelledError:
            terminal = _Gone()
        except asyncio.TimeoutError:
            terminal = _TimedOut()
        except Exception as exc:
            terminal = _TimedOut() if _is_timeout(exc) else _BrowserFailed()
        finally:
            if not self.ready.done():
                self.ready.set_exception(terminal)
            if self._op_task is not None and not self._op_task.done():
                self._op_task.cancel()
                self._op_task.add_done_callback(_consume)
                self._op_task = None
            if agen is not None:
                try:
                    # Same task as __anext__; no asyncio.wait_for child task.
                    await agen.aclose()
                except BaseException:
                    pass
            self._inflight = 0
            self.closed.set()
            self._on_close(self)
            if current is not None and not current.future.done():
                current.future.set_exception(terminal)
            while True:
                try:
                    pending = self._queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if pending is not None and not pending.future.done():
                    pending.future.set_exception(_Gone())

    async def evaluate(self, script: str, arg: Any, timeout: float) -> Any:
        if self.closed.is_set() or (self._task is not None and self._task.done()):
            raise _Gone()
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        future.add_done_callback(_consume)
        self._queue.put_nowait(_Eval(future, script, arg, timeout))
        return await future

    async def close(self) -> None:
        if self.closed.is_set():
            return
        if self._task is None:
            self.closed.set()
            self._on_close(self)
            return
        if not self._closing:
            self._closing = True
            self._queue.put_nowait(None)
        try:
            await asyncio.wait_for(self.closed.wait(), CLOSE_TIMEOUT)
        except asyncio.TimeoutError:
            self._task.cancel()
            with suppress(BaseException):
                await asyncio.wait_for(self._task, CLOSE_TIMEOUT)


class _Manager:
    def __init__(
        self, factory: BrowserFactory, ttl: float, max_sessions: int
    ) -> None:
        self._factory = factory
        self._ttl = ttl
        self._max = max_sessions
        self._sessions: dict[str, _Session] = {}
        self._lock = asyncio.Lock()
        self._closing = False
        self._reaper: asyncio.Task[None] | None = None

    async def start(self) -> None:
        self._reaper = asyncio.create_task(self._reap(), name="js-reaper")

    async def create(
        self,
        url: str,
        proxy: str | None,
        wait_for: str | None,
        timeout_ms: int,
    ) -> tuple[_Session, dict[str, str]]:
        async with self._lock:
            if self._closing:
                raise _Gone()
            if len(self._sessions) >= self._max:
                raise _AtCapacity()
            session = _Session(
                self._factory, proxy, url, wait_for, timeout_ms, self._forget
            )
            # Reserve capacity before the browser is created.
            self._sessions[session.id] = session
            try:
                session.start()
            except BaseException:
                self._sessions.pop(session.id, None)
                raise
        try:
            info = await asyncio.wait_for(
                asyncio.shield(session.ready), session._create_timeout + 5
            )
        except BaseException:
            await session.close()
            self._forget(session)
            raise
        return session, info

    async def evaluate(
        self, session_id: str, script: str, arg: Any, timeout_ms: int
    ) -> Any:
        session = self._sessions.get(session_id)
        if session is None or session.closed.is_set():
            raise _Gone()
        return await session.evaluate(script, arg, timeout_ms / 1000.0)

    async def delete(self, session_id: str) -> None:
        session = self._sessions.get(session_id)
        if session is None:
            raise _Gone()
        await session.close()
        self._forget(session)

    def _forget(self, session: _Session) -> None:
        if self._sessions.get(session.id) is session:
            self._sessions.pop(session.id, None)

    async def _reap(self) -> None:
        interval = max(0.05, min(1.0, self._ttl / 4.0))
        while True:
            await asyncio.sleep(interval)
            now = monotonic()
            for session in list(self._sessions.values()):
                if session.idle and now - session.last_used >= self._ttl:
                    await session.close()
                    self._forget(session)

    async def shutdown(self) -> None:
        self._closing = True
        if self._reaper is not None:
            self._reaper.cancel()
            with suppress(BaseException):
                await self._reaper
        sessions = list(self._sessions.values())
        self._sessions.clear()
        if sessions:
            await asyncio.gather(
                *(session.close() for session in sessions), return_exceptions=True
            )


class CreateSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str
    proxy: str | None = None
    wait_for: str | None = None
    timeout_ms: int = Field(default=60000, ge=1, le=120000)


class EvaluateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    script: str
    arg: Any = None
    timeout_ms: int = Field(default=30000, ge=1, le=120000)


def _env_float(name: str, default: float, low: float, high: float) -> float:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise RuntimeError(f"{name} must be a number") from None
    if not math.isfinite(value) or not low <= value <= high:
        raise RuntimeError(f"{name} is out of range")
    return value


def _env_int(name: str, default: int, low: int, high: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise RuntimeError(f"{name} must be an integer") from None
    if not low <= value <= high:
        raise RuntimeError(f"{name} is out of range")
    return value


def _validate_url(value: str, *, proxy: bool) -> None:
    limit = MAX_PROXY if proxy else MAX_URL
    if not value or len(value) > limit:
        raise HTTPException(422, "invalid request")
    if any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7F for c in value):
        raise HTTPException(422, "invalid request")
    try:
        parts = urlsplit(value)
        _ = parts.port
        host = parts.hostname
    except (ValueError, UnicodeError):
        raise HTTPException(422, "invalid request") from None
    schemes = ("http", "https", "socks5") if proxy else ("http", "https")
    if parts.scheme.lower() not in schemes or not host:
        raise HTTPException(422, "invalid request")
    if parts.username is not None or parts.password is not None:
        raise HTTPException(422, "invalid request")


def _validate_create(payload: CreateSessionRequest) -> None:
    _validate_url(payload.url, proxy=False)
    if payload.proxy is not None:
        _validate_url(payload.proxy, proxy=True)
    if payload.wait_for is not None:
        if not payload.wait_for or len(payload.wait_for) > MAX_WAIT_FOR:
            raise HTTPException(422, "invalid request")


def _validate_evaluate(payload: EvaluateRequest) -> None:
    if not payload.script or len(payload.script) > MAX_SCRIPT:
        raise HTTPException(422, "invalid request")
    if payload.arg is not None:
        try:
            raw = json.dumps(
                payload.arg, ensure_ascii=False, separators=(",", ":")
            )
        except (TypeError, ValueError):
            raise HTTPException(422, "invalid request") from None
        if len(raw) > MAX_ARG:
            raise HTTPException(422, "invalid request")


async def _read_body(request: Request, model: type[BaseModel]) -> Any:
    length = request.headers.get("content-length")
    if length is not None:
        try:
            size = int(length)
        except ValueError:
            raise HTTPException(400, "invalid request") from None
        if size < 0:
            raise HTTPException(400, "invalid request")
        if size > MAX_BODY:
            raise HTTPException(413, "request too large")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BODY:
            raise HTTPException(413, "request too large")
        body.extend(chunk)
    try:
        return model.model_validate_json(bytes(body))
    except (ValidationError, ValueError, UnicodeError):
        raise HTTPException(422, "invalid request") from None


def _checked(payload: dict[str, Any]) -> dict[str, Any]:
    try:
        raw = json.dumps(
            payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        )
        size = len(raw.encode("utf-8"))
    except (TypeError, ValueError, UnicodeError):
        raise HTTPException(502, "invalid result") from None
    if size > MAX_RESULT:
        raise HTTPException(413, "response too large")
    return payload


def create_app(
    browser_factory: BrowserFactory | None = None,
    ttl: float | None = None,
    max_sessions: int | None = None,
) -> FastAPI:
    factory = browser_factory or _default_factory
    if ttl is None:
        ttl = _env_float(
            "COMPANION_SESSION_TTL", DEFAULT_TTL, TTL_MIN, TTL_MAX
        )
    elif not math.isfinite(ttl) or ttl <= 0:
        raise RuntimeError("invalid ttl")
    if max_sessions is None:
        max_sessions = _env_int(
            "COMPANION_MAX_SESSIONS",
            DEFAULT_MAX_SESSIONS,
            SESSIONS_MIN,
            SESSIONS_MAX,
        )
    elif max_sessions < 1:
        raise RuntimeError("invalid max_sessions")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
        manager = _Manager(factory, float(ttl), int(max_sessions))
        app.state.manager = manager
        await manager.start()
        try:
            yield
        finally:
            await manager.shutdown()

    app = FastAPI(title="ByparrPlus JS sessions", lifespan=lifespan)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(status_code=422, content={"detail": "invalid request"})

    @app.exception_handler(Exception)
    async def _internal_error(request: Request, exc: Exception) -> JSONResponse:
        return JSONResponse(status_code=500, content={"detail": "internal error"})

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    router = APIRouter(prefix="/sessions")

    @router.post("")
    async def create_session(request: Request) -> dict[str, Any]:
        payload = await _read_body(request, CreateSessionRequest)
        _validate_create(payload)
        try:
            session, info = await request.app.state.manager.create(
                payload.url, payload.proxy, payload.wait_for, payload.timeout_ms
            )
        except _AtCapacity:
            raise HTTPException(409, "capacity reached") from None
        except _TimedOut:
            raise HTTPException(504, "timeout") from None
        except _Gone:
            raise HTTPException(503, "service unavailable") from None
        except _BrowserFailed:
            raise HTTPException(502, "browser error") from None
        except asyncio.TimeoutError:
            raise HTTPException(504, "timeout") from None
        try:
            return _checked(
                {"id": session.id, "url": info["url"], "title": info["title"]}
            )
        except HTTPException:
            with suppress(_Gone):
                await request.app.state.manager.delete(session.id)
            raise

    @router.post("/{session_id}/evaluate")
    async def evaluate_session(session_id: str, request: Request) -> dict[str, Any]:
        payload = await _read_body(request, EvaluateRequest)
        _validate_evaluate(payload)
        try:
            result = await request.app.state.manager.evaluate(
                session_id, payload.script, payload.arg, payload.timeout_ms
            )
        except _Gone:
            raise HTTPException(404, "session not found") from None
        except _TimedOut:
            raise HTTPException(504, "timeout") from None
        except _BrowserFailed:
            raise HTTPException(502, "browser error") from None
        return _checked({"result": result})

    @router.delete("/{session_id}", status_code=204)
    async def delete_session(session_id: str, request: Request) -> Response:
        try:
            await request.app.state.manager.delete(session_id)
        except _Gone:
            raise HTTPException(404, "session not found") from None
        return Response(status_code=204)

    app.include_router(router)
    return app


app = create_app()
