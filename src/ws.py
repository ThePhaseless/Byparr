"""
Optional Playwright-over-WebSocket control mode.

Allowed with ``BROWSER_WS_HOST`` (and optional ``BROWSER_WS_PORT``). The browser
launches on demand at the first ``GET /ws_endpoint`` and stays up for the
process lifetime; the URL is also on ``app.state.ws_server.ws_endpoint``. Bind
it to loopback: the endpoint grants full browser control with no authentication.

Telemetry prefs are the same ``LAUNCH_PREFS`` as the HTTP path (issue #459);
``launch_server`` measures egress timezone/locale itself through the proxy.
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI
from invisible_playwright import launch_server

from src.consts import (
    BROWSER_LOCALE,
    BROWSER_TIMEZONE,
    BROWSER_WS_HOST,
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
