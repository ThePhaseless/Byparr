import asyncio
import logging
import math
import threading
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import nullcontext
from typing import Annotated, NamedTuple, cast

from fastapi import Header
from invisible_core import (
    Exit,
    GeoTimezoneError,
    SessionGeo,
    ensure_geoip_mmdb,
    prepare_session_geo,
)
from invisible_core import _geo as invisible_geo  # pyright: ignore[reportPrivateUsage]
# shortcut: private invisible-core helper (no public zone mapper in 79.93.0), switch when invisible-core exports one.
from invisible_core._zone_name import exit_zone_name  # pyright: ignore[reportPrivateUsage]
from invisible_playwright.async_api import InvisiblePlaywright
from playwright.async_api import Browser, BrowserContext, Page
from pydantic import BaseModel, Field
from tzlocal import get_localzone_name

from src.consts import (
    BROWSER_LOCALE,
    BROWSER_TELEMETRY,
    BROWSER_TIMEZONE,
    LOG_LEVEL,
    MAX_CONCURRENT_BROWSERS,
    PROXY_PASSWORD,
    PROXY_SERVER,
    PROXY_USERNAME,
)

logger = logging.getLogger("uvicorn.error")
logger.setLevel(LOG_LEVEL)
if len(logger.handlers) == 0:
    logger.addHandler(logging.StreamHandler())


class TimeoutTimer(BaseModel):
    duration: int  # in seconds
    start_time: float = Field(default_factory=time.perf_counter)

    def remaining(self) -> float:
        """Get remaining time in seconds."""
        return max(0, self.duration - (time.perf_counter() - self.start_time))


MIN_WAIT_MS = 1.0


def remaining_ms(timer: TimeoutTimer) -> float:
    """Milliseconds left, never 0 - Playwright reads that as no timeout at all."""
    return max(MIN_WAIT_MS, timer.remaining() * 1000)


class BrowserDepClass(NamedTuple):
    page: Page
    context: BrowserContext


GEO_RETRY_SECONDS = 600


class RememberedLookup:
    """
    Remember the direct exit invisible-core measures on every browser launch.

    An exit with an IPv4 address is kept until restart, a failed one for
    GEO_RETRY_SECONDS. An IPv6-only exit, which invisible-core refuses, is
    measured again on the next launch. A proxied measurement always passes
    through, since each proxy has its own exit.
    """

    def __init__(self, lookup: Callable[..., Exit]) -> None:
        """Wrap ``lookup``, kept public so tests can patch it."""
        self.lookup = lookup
        self._lock = threading.Lock()
        self._exit: Exit | None = None
        self._expires_at = 0.0

    def __call__(
        self, proxy: dict[str, str] | None, *args: object, **kwargs: object
    ) -> Exit:
        """Measure through the proxy, or return the remembered direct exit."""
        if proxy:
            return self.lookup(proxy, *args, **kwargs)
        with self._lock:
            if self._exit is None or time.monotonic() >= self._expires_at:
                self._exit = self.lookup(None, *args, **kwargs)
                if self._exit.v4:
                    self._expires_at = math.inf
                elif self._exit.v6:
                    self._expires_at = 0.0
                else:
                    self._expires_at = time.monotonic() + GEO_RETRY_SECONDS
            return self._exit

    def clear(self) -> None:
        """Forget the remembered exit."""
        with self._lock:
            self._exit, self._expires_at = None, 0.0


# shortcut: private invisible-core seam (measure_exit keeps nothing between launches and has no parameter for it in 79.93.0); tests/utils_test.py guards it, switch to an upstream option if one appears.
measure_exit = RememberedLookup(invisible_geo.measure_exit)
invisible_geo.measure_exit = measure_exit


TELEMETRY_OFF_PREFS = {
    "datareporting.healthreport.uploadEnabled": False,
    # Without this, Firefox still sends a deletion request on every launch.
    "telemetry.fog.test.localhost_port": -1,
}


class BrowserGeo(NamedTuple):
    timezone: str
    locale: str
    expires_at: float = math.inf


_geo_lock = asyncio.Lock()
_geo: BrowserGeo | None = None


def resolve_browser_geo() -> BrowserGeo:
    """Resolve the timezone and locale of a session without a proxy."""
    try:
        geo = prepare_session_geo(
            BROWSER_TIMEZONE or "", None, BROWSER_LOCALE or "auto"
        )
    except GeoTimezoneError as exc:
        # Since invisible-core 49.46 a failed "auto" lookup raises instead of
        # returning an empty zone; the host zone below is still the fallback.
        logger.debug("Egress geo lookup failed: %s", exc)
        geo = SessionGeo("", Exit.unmeasured(proxied=False))
    locale = BROWSER_LOCALE or (geo.locale.primary if geo.locale else "en-US")
    if geo.timezone:
        logger.info("Browser timezone %s, locale %s", geo.timezone, locale)
        return BrowserGeo(geo.timezone, locale)
    timezone = exit_zone_name(get_localzone_name() or "UTC", None)
    logger.warning(
        "Could not resolve the timezone from the egress IP, using %s and locale %s "
        "for %d seconds. Set BROWSER_TIMEZONE and BROWSER_LOCALE to not depend on it.",
        timezone,
        locale,
        GEO_RETRY_SECONDS,
    )
    return BrowserGeo(timezone, locale, time.monotonic() + GEO_RETRY_SECONDS)


async def get_browser_geo() -> BrowserGeo:
    """Per-process cache of resolve_browser_geo()."""
    global _geo  # noqa: PLW0603
    async with _geo_lock:
        if _geo is None or time.monotonic() >= _geo.expires_at:
            _geo = await asyncio.to_thread(resolve_browser_geo)
        return _geo


_warm_lock = asyncio.Lock()
_warmed = False


def _warm_geoip_database() -> None:
    try:
        ensure_geoip_mmdb()
    except Exception as exc:
        logger.warning(
            "Could not get the GeoIP database: %s. Browsers start without it; "
            "the next browser launch retries.",
            exc,
        )


async def warm_up() -> None:
    """
    Fetch the GeoIP database and, without a proxy, the egress geo once.

    Every browser launch waits for this, so a fresh container downloads the
    database once instead of once per concurrent first request. A failed egress
    measurement is kept by RememberedLookup for GEO_RETRY_SECONDS; a missing
    GeoIP database is fetched again by the next launch.
    """
    global _warmed  # noqa: PLW0603
    async with _warm_lock:
        if _warmed:
            return
        logger.info(
            "Fetching the GeoIP database and egress IP before starting browsers"
        )
        lookups: list[Awaitable[object]] = [asyncio.to_thread(_warm_geoip_database)]
        # With PROXY_SERVER every session is proxied, so the direct IP is never used.
        if not PROXY_SERVER:
            lookups.append(get_browser_geo())
        await asyncio.gather(*lookups)
        _warmed = True


# A request over the limit waits here before its maxTimeout starts.
_browser_slots = (
    asyncio.Semaphore(MAX_CONCURRENT_BROWSERS)
    if MAX_CONCURRENT_BROWSERS > 0
    else nullcontext()
)


async def get_browser(
    x_proxy_server: Annotated[
        str | None,
        Header(
            alias="X-Proxy-Server",
            description="Override proxy server for this request in protocol://host:port format.",
        ),
    ] = None,
    x_proxy_username: Annotated[
        str | None,
        Header(
            alias="X-Proxy-Username",
        ),
    ] = None,
    x_proxy_password: Annotated[
        str | None,
        Header(
            alias="X-Proxy-Password",
        ),
    ] = None,
) -> AsyncGenerator[BrowserDepClass]:
    """Get InvisiblePlaywright browser instance."""
    # The lifespan already ran it under uvicorn; this covers callers without one.
    await warm_up()
    header_server = x_proxy_server
    header_username = x_proxy_username
    header_password = x_proxy_password

    proxy_config = None
    timezone = BROWSER_TIMEZONE or ""
    locale = BROWSER_LOCALE or "auto"

    if header_server:
        proxy_config = {
            "server": header_server,
            "username": header_username,
            "password": header_password,
        }
    elif PROXY_SERVER:
        proxy_config = {
            "server": PROXY_SERVER,
            "username": PROXY_USERNAME,
            "password": PROXY_PASSWORD,
        }
    else:
        timezone, locale, _ = await get_browser_geo()

    async with (
        _browser_slots,
        InvisiblePlaywright(
            headless=True,
            proxy=proxy_config,
            humanize=True,
            locale=locale,
            timezone=timezone,
            extra_prefs={
                "devtools.jsonview.enabled": False,
                "browser.tabs.remote.useCrossOriginOpenerPolicy": False,
                "browser.tabs.remote.useCrossOriginEmbedderPolicy": False,
                "dom.security.https_first": False,
                **({} if BROWSER_TELEMETRY else TELEMETRY_OFF_PREFS),
            },
        ) as browser_raw,
    ):
        # InvisiblePlaywright yields a Browser instance
        browser = cast("Browser", browser_raw)
        context = await browser.new_context()
        page = await context.new_page()
        yield BrowserDepClass(page, context)
