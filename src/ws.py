"""
Optional Playwright-over-WebSocket control mode.

Allowed with ``BROWSER_WS_HOST`` (and optional ``BROWSER_WS_PORT``). The browser
launches on demand at the first ``GET /ws_endpoint`` and stays up while clients
connect; ``watch_ws_idle`` closes it after ``BROWSER_WS_IDLE_SECONDS`` without
any client, and the next ``/ws_endpoint`` call relaunches it. ``BROWSER_WS_PATH``
pins the URL path (default ``byparr``) so the endpoint stays predictable across
relaunches; pass an empty ``BROWSER_WS_PATH`` for a random one per launch. The
URL is also on ``app.state.ws_server.ws_endpoint``. Bind it to loopback: the
endpoint grants full browser control with no authentication.

Telemetry prefs are the same ``LAUNCH_PREFS`` as the HTTP path (issue #459);
``launch_server`` measures egress timezone/locale itself through the proxy.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from fastapi import FastAPI
from invisible_playwright import launch_server

from src.consts import (
    BROWSER_IDLE_POLL_SECONDS,
    BROWSER_LOCALE,
    BROWSER_TIMEZONE,
    BROWSER_WS_HOST,
    BROWSER_WS_IDLE_SECONDS,
    BROWSER_WS_PATH,
    BROWSER_WS_PORT,
    PROXY_PASSWORD,
    PROXY_SERVER,
    PROXY_USERNAME,
)
from src.utils import LAUNCH_PREFS, logger


def start_ws_server(app: FastAPI) -> object | None:
    """Launch the WebSocket browser server; no-op unless BROWSER_WS_HOST is set."""
    if not BROWSER_WS_HOST:
        return None
    proxy: dict[str, Any] | None = None
    if PROXY_SERVER:
        proxy = {
            "server": PROXY_SERVER,
            "username": PROXY_USERNAME,
            "password": PROXY_PASSWORD,
        }
    server = launch_server(
        host=BROWSER_WS_HOST,
        port=BROWSER_WS_PORT,
        path=BROWSER_WS_PATH or None,
        headless=True,
        humanize=True,
        locale=BROWSER_LOCALE or "auto",
        timezone=BROWSER_TIMEZONE or "",
        proxy=proxy,
        extra_prefs=LAUNCH_PREFS,
    )
    app.state.ws_server = server
    logger.info("Playwright WebSocket endpoint: %s", server.ws_endpoint)
    return server


async def watch_ws_idle(app: FastAPI, poll_seconds: float = BROWSER_IDLE_POLL_SECONDS) -> None:
    """Close the WebSocket browser after BROWSER_WS_IDLE_SECONDS without clients.

    One task per app, started by the ``/ws_endpoint`` route after a launch; it
    never exits on its own — after closing an idle browser it keeps watching so
    the next generation (the next ``/ws_endpoint`` launch) is swept too (audit M5).
    """
    empty_since: float | None = None
    while True:
        await asyncio.sleep(poll_seconds)
        server = getattr(app.state, "ws_server", None)
        if server is None:
            empty_since = None  # wait for the next launch instead of exiting
            continue
        # ponytail: reads invisible-playwright's private RemoteEndpoint.clients;
        # if it ever disappears the sweep fails "busy" and the browser just stays up.
        clients = getattr(getattr(server, "_endpoint", None), "clients", None)
        if clients is None or len(clients) > 0:
            empty_since = None
            continue
        now = time.monotonic()
        if empty_since is None:
            empty_since = now
            continue
        if now - empty_since >= BROWSER_WS_IDLE_SECONDS:
            await server.aclose()
            app.state.ws_server = None
            empty_since = None
            logger.info(
                "Idle Playwright WebSocket browser closed after %s s without clients; "
                "the next /ws_endpoint call relaunches it",
                BROWSER_WS_IDLE_SECONDS,
            )
