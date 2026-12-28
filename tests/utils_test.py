# pyright: reportPrivateUsage=false, reportPrivateImportUsage=false
import asyncio
import logging
import math
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import DEFAULT, AsyncMock, MagicMock, patch

import pytest
from invisible_core import Exit, GeoTimezoneError, SessionGeo, SessionLocale
from invisible_core._zone_name import given_zone
from invisible_playwright.async_api import prepare_session_geo

from src import utils
from src.consts import Settings

EGRESS_IP = "203.0.113.7"


def direct_exit(ip: str | None) -> Exit:
    """Build the exit measure_exit returns without a proxy; None is a failed measurement."""
    return replace(
        Exit.unmeasured(proxied=False),
        seen=ip,
        v4=ip,
        seen_error=None if ip else GeoTimezoneError("blocked"),
    )


BERLIN = SessionGeo(
    "Europe/Berlin",
    direct_exit(EGRESS_IP),
    locale=SessionLocale(languages=("de", "en-US", "en"), region="DE"),
)
FAILED = SessionGeo(
    "",
    direct_exit(None),
    locale=SessionLocale(languages=("en-US", "en"), region="US"),
)


@pytest.fixture(autouse=True)
def fresh_geo_cache(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every test starts with nothing resolved and the warm-up already done."""
    monkeypatch.setattr(utils, "_geo", None)
    monkeypatch.setattr(utils, "_geo_lock", asyncio.Lock())
    monkeypatch.setattr(utils, "_warm_lock", asyncio.Lock())
    monkeypatch.setattr(utils, "_warmed", True)
    utils.measure_exit.clear()
    yield
    utils.measure_exit.clear()


@pytest.mark.asyncio
async def test_egress_lookup_runs_once_per_process():
    """Concurrent first requests and every later one share a single lookup."""
    with patch("src.utils.prepare_session_geo", return_value=BERLIN) as lookup:
        results = await asyncio.gather(*(utils.get_browser_geo() for _ in range(3)))
        results.append(await utils.get_browser_geo())

    lookup.assert_called_once_with("", None, "auto")
    assert set(results) == {utils.BrowserGeo("Europe/Berlin", "de", math.inf)}


@pytest.mark.asyncio
async def test_failed_lookup_uses_host_timezone_then_retries(
    monkeypatch: pytest.MonkeyPatch,
):
    """A failed lookup is not repaid per request, but is retried later."""
    with (
        patch("src.utils.get_localzone_name", return_value="Asia/Shanghai"),
        patch("src.utils.prepare_session_geo", return_value=FAILED) as lookup,
    ):
        geo = await utils.get_browser_geo()
        assert (geo.timezone, geo.locale) == ("Asia/Shanghai", "en-US")
        await utils.get_browser_geo()
        assert lookup.call_count == 1

        monkeypatch.setattr(utils, "_geo", geo._replace(expires_at=0))
        await utils.get_browser_geo()
        assert lookup.call_count == 2  # noqa: PLR2004


@pytest.mark.parametrize(
    ("host_zone", "expected"),
    [(None, "Etc/UTC"), ("Etc/GMT", "Etc/UTC"), ("Europe/Busingen", "Europe/Berlin")],
)
@pytest.mark.asyncio
async def test_failed_lookup_falls_back_to_a_zone_the_launch_accepts(
    host_zone: str | None, expected: str
):
    """No host zone (the Docker image) is UTC; a zone invisible-core refuses is mapped."""
    with (
        patch("src.utils.get_localzone_name", return_value=host_zone),
        patch("src.utils.prepare_session_geo", return_value=FAILED),
    ):
        geo = await utils.get_browser_geo()

    assert geo.timezone == expected
    assert given_zone(geo.timezone) == expected


@pytest.mark.asyncio
async def test_raised_lookup_falls_back_to_host_timezone():
    """invisible-core >=49.46 raises on a failed "auto" lookup; it must not escape."""
    with (
        patch("src.utils.get_localzone_name", return_value="Asia/Shanghai"),
        patch(
            "src.utils.prepare_session_geo",
            side_effect=GeoTimezoneError("egress IP discovery failed"),
        ),
    ):
        geo = await utils.get_browser_geo()

    assert (geo.timezone, geo.locale) == ("Asia/Shanghai", "en-US")
    assert geo.expires_at != math.inf  # retried later, like any failed lookup


@pytest.mark.asyncio
async def test_explicit_timezone_and_locale_survive_a_failed_lookup():
    """The egress IP is always looked up now, but explicit values do not need it."""
    with (
        patch("src.utils.BROWSER_TIMEZONE", "Asia/Shanghai"),
        patch("src.utils.BROWSER_LOCALE", "zh-CN"),
        patch.object(utils.measure_exit, "lookup", return_value=direct_exit(None)),
        patch("invisible_core._geo.ensure_geoip_mmdb") as geoip,
    ):
        geo = await utils.get_browser_geo()

    assert geo == utils.BrowserGeo("Asia/Shanghai", "zh-CN", math.inf)
    geoip.assert_not_called()


def fake_invisible_playwright() -> MagicMock:
    """Stand-in for InvisiblePlaywright that records how it was built."""
    browser = MagicMock()
    browser.new_context = AsyncMock(return_value=AsyncMock())
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=browser)
    session.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=session)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("proxy_header", "expected"),
    [
        (None, {"timezone": "Europe/Berlin", "locale": "de"}),
        ("socks5://proxy.test:1080", {"timezone": "", "locale": "auto"}),
    ],
)
async def test_proxy_sessions_resolve_their_own_egress(
    proxy_header: str | None, expected: dict[str, str]
):
    """The cache only covers direct sessions; a proxy's egress is its own."""
    launcher = fake_invisible_playwright()
    with (
        patch("src.utils.PROXY_SERVER", None),
        patch("src.utils.InvisiblePlaywright", launcher),
        patch("src.utils.prepare_session_geo", return_value=BERLIN) as lookup,
    ):
        async for _ in utils.get_browser(x_proxy_server=proxy_header):
            pass

    kwargs = launcher.call_args.kwargs
    assert {"timezone": kwargs["timezone"], "locale": kwargs["locale"]} == expected
    assert lookup.called is (proxy_header is None)


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_telemetry_prefs_are_only_set_when_it_is_turned_off(*, enabled: bool):
    """By default the browser keeps the telemetry settings of a retail Firefox."""
    launcher = fake_invisible_playwright()
    with (
        patch("src.utils.BROWSER_TELEMETRY", enabled),
        patch("src.utils.InvisiblePlaywright", launcher),
        patch("src.utils.prepare_session_geo", return_value=BERLIN),
    ):
        async for _ in utils.get_browser():
            pass

    prefs = launcher.call_args.kwargs["extra_prefs"]
    telemetry = {k: v for k, v in prefs.items() if "telemetry" in k or "report" in k}
    assert telemetry == (
        {}
        if enabled
        else {
            "datareporting.healthreport.uploadEnabled": False,
            "telemetry.fog.test.localhost_port": -1,
        }
    )
    assert prefs["dom.security.https_first"] is False


def test_browser_telemetry_is_on_by_default(monkeypatch: pytest.MonkeyPatch):
    """BROWSER_TELEMETRY=false is the only way to turn it off."""
    monkeypatch.delenv("BROWSER_TELEMETRY", raising=False)
    assert Settings(_env_file=None).browser_telemetry is True
    monkeypatch.setenv("BROWSER_TELEMETRY", "false")
    assert Settings(_env_file=None).browser_telemetry is False


def test_launches_reuse_one_exit_measurement():
    """Seam guard: the launcher's geo step goes through the remembered exit."""
    with (
        patch.object(
            utils.measure_exit, "lookup", return_value=direct_exit(EGRESS_IP)
        ) as measure,
        patch("invisible_core._geo.ensure_geoip_mmdb", return_value=Path("geo.mmdb")),
        patch("invisible_core._geo.ip_to_coordinates", return_value=(52.5, 13.4)),
    ):
        results = [
            prepare_session_geo("Europe/Berlin", None, "de-DE", seed=1)
            for _ in range(3)
        ]

    assert measure.call_count == 1
    assert measure.call_args.args[0] is None
    assert {geo.exit.seen for geo in results} == {EGRESS_IP}


def test_failed_lookup_is_skipped_until_the_window_ends():
    """A failed measurement is kept for GEO_RETRY_SECONDS instead of repaid per launch."""
    exit_ = direct_exit(None)
    now = time.monotonic()
    with patch.object(utils.measure_exit, "lookup", return_value=exit_) as measure:
        with patch("src.utils.time.monotonic", return_value=now):
            for _ in range(2):
                assert utils.measure_exit(None, ()) is exit_
        assert measure.call_count == 1

        with patch(
            "src.utils.time.monotonic", return_value=now + utils.GEO_RETRY_SECONDS - 1
        ):
            utils.measure_exit(None, ())
        assert measure.call_count == 1

        with patch(
            "src.utils.time.monotonic", return_value=now + utils.GEO_RETRY_SECONDS
        ):
            utils.measure_exit(None, ())
        assert measure.call_count == 2  # noqa: PLR2004


def test_ipv6_only_exit_is_measured_again():
    """invisible-core refuses an IPv6-only direct exit, so one IPv4 miss is not kept."""
    ipv6_only = replace(direct_exit(None), seen="2001:db8::1", v6="2001:db8::1")
    with patch.object(
        utils.measure_exit,
        "lookup",
        side_effect=[ipv6_only, direct_exit(EGRESS_IP), direct_exit(EGRESS_IP)],
    ) as measure:
        assert utils.measure_exit(None, ()) is ipv6_only
        assert utils.measure_exit(None, ()).v4 == EGRESS_IP
        assert utils.measure_exit(None, ()).v4 == EGRESS_IP
    assert measure.call_count == 2  # noqa: PLR2004


def test_successful_exit_is_kept_until_restart():
    """An exit with IPv4 is measured once per process."""
    now = time.monotonic()
    with patch.object(
        utils.measure_exit, "lookup", return_value=direct_exit(EGRESS_IP)
    ) as measure:
        with patch("src.utils.time.monotonic", return_value=now):
            first = utils.measure_exit(None, ())
        with patch(
            "src.utils.time.monotonic", return_value=now + 10 * utils.GEO_RETRY_SECONDS
        ):
            second = utils.measure_exit(None, ())

    assert measure.call_count == 1
    assert first.seen == second.seen == EGRESS_IP


def test_proxied_measurements_are_not_cached():
    """Each proxy has its own exit, so proxied measurements always pass through."""
    proxy = {"server": "socks5://proxy.test:1080"}
    with patch.object(
        utils.measure_exit, "lookup", return_value=direct_exit(EGRESS_IP)
    ) as measure:
        for _ in range(2):
            utils.measure_exit(proxy, (), timeout=5)
    assert measure.call_count == 2  # noqa: PLR2004
    measure.assert_called_with(proxy, (), timeout=5)


def test_concurrent_first_lookups_share_one_request():
    """Threads that ask at once wait for the one measurement already running."""

    def slow_lookup(*_: object, **__: object) -> Exit:
        time.sleep(0.05)
        return direct_exit(EGRESS_IP)

    with (
        patch.object(utils.measure_exit, "lookup", side_effect=slow_lookup) as measure,
        ThreadPoolExecutor(4) as pool,
    ):
        results = list(pool.map(lambda _: utils.measure_exit(None, ()), range(4)))

    assert [exit_.seen for exit_ in results] == [EGRESS_IP] * 4
    assert measure.call_count == 1


async def drain_browser(**kwargs: str | None) -> None:
    """Run get_browser() to the end, as FastAPI does for one request."""
    async for _ in utils.get_browser(**kwargs):
        pass


@pytest.mark.asyncio
async def test_warm_up_runs_once_before_any_browser(monkeypatch: pytest.MonkeyPatch):
    """Concurrent first launches wait for one warm-up instead of each fetching."""
    monkeypatch.setattr(utils, "_warmed", False)

    def slow(value: object) -> Callable[..., object]:
        def lookup(*_: object, **__: object) -> object:
            time.sleep(0.05)
            return value

        return lookup

    launcher = fake_invisible_playwright()
    seen: list[tuple[bool, int, int]] = []
    with (
        patch("src.utils.PROXY_SERVER", None),
        patch("src.utils.BROWSER_LOCALE", "de-DE"),
        patch("src.utils.InvisiblePlaywright", launcher),
        patch.object(
            utils.measure_exit, "lookup", side_effect=slow(direct_exit(EGRESS_IP))
        ) as ip,
        patch(
            "src.utils.ensure_geoip_mmdb", side_effect=slow(Path("geo.mmdb"))
        ) as geoip,
        patch("invisible_core._geo.ensure_geoip_mmdb", return_value=Path("geo.mmdb")),
        patch("invisible_core._geo.ip_to_coordinates", return_value=(52.5, 13.4)),
        patch("invisible_core._geo.ip_to_timezone", return_value="Europe/Berlin"),
    ):

        def record(**_: object) -> object:
            seen.append((utils._warmed, ip.call_count, geoip.call_count))  # noqa: SLF001
            return DEFAULT

        launcher.side_effect = record
        await asyncio.gather(*(drain_browser() for _ in range(3)))

    ip.assert_called_once()
    geoip.assert_called_once_with()
    assert seen == [(True, 1, 1)] * 3
    assert launcher.call_args.kwargs["timezone"] == "Europe/Berlin"


@pytest.mark.asyncio
async def test_failed_warm_up_still_serves_with_the_fallback(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    """A failed warm-up logs one warning per fact and browsers use the fallback."""
    monkeypatch.setattr(utils, "_warmed", False)
    caplog.set_level(logging.WARNING, logger="uvicorn.error")
    launcher = fake_invisible_playwright()
    with (
        patch("src.utils.PROXY_SERVER", None),
        patch("src.utils.get_localzone_name", return_value=None),
        patch("src.utils.InvisiblePlaywright", launcher),
        patch.object(
            utils.measure_exit, "lookup", return_value=direct_exit(None)
        ) as ip,
        patch(
            "src.utils.ensure_geoip_mmdb",
            side_effect=RuntimeError("geoip mmdb unavailable"),
        ) as geoip,
    ):
        await utils.warm_up()
        assert utils._warmed is True  # noqa: SLF001

        messages = [
            r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING
        ]
        assert len([m for m in messages if "GeoIP" in m]) == 1
        assert len([m for m in messages if "timezone" in m]) == 1

        await drain_browser()

    kwargs = launcher.call_args.kwargs
    assert (kwargs["timezone"], kwargs["locale"]) == ("Etc/UTC", "en-US")
    assert (ip.call_count, geoip.call_count) == (1, 1)


@pytest.mark.asyncio
async def test_warm_up_skips_the_direct_egress_behind_a_proxy(
    monkeypatch: pytest.MonkeyPatch,
):
    """With PROXY_SERVER set every session is proxied, so the direct IP is unused."""
    monkeypatch.setattr(utils, "_warmed", False)
    with (
        patch("src.utils.PROXY_SERVER", "socks5://proxy.test:1080"),
        patch.object(utils.measure_exit, "lookup") as ip,
        patch("src.utils.ensure_geoip_mmdb", return_value=Path("geo.mmdb")) as geoip,
    ):
        await utils.warm_up()

    geoip.assert_called_once_with()
    ip.assert_not_called()
    assert utils._geo is None  # noqa: SLF001


@pytest.mark.asyncio
async def test_warm_up_is_a_no_op_once_done(monkeypatch: pytest.MonkeyPatch):
    """The _warmed flag short-circuits a second call."""
    monkeypatch.setattr(utils, "_warmed", False)
    with (
        patch("src.utils.PROXY_SERVER", None),
        patch("src.utils.prepare_session_geo", return_value=BERLIN),
        patch("src.utils.ensure_geoip_mmdb") as geoip,
    ):
        await utils.warm_up()
        await utils.warm_up()

    assert geoip.call_count == 1


@pytest.mark.asyncio
async def test_browser_concurrency_is_capped():
    """Concurrent get_browser calls never use more browsers than there are slots."""
    active = 0
    peak = 0
    completed = 0

    def gated_launcher(**_: object) -> MagicMock:
        browser = MagicMock()
        browser.new_context = AsyncMock(return_value=AsyncMock())

        async def enter() -> MagicMock:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.02)
            return browser

        async def exit_session(*_: object) -> bool:
            nonlocal active, completed
            active -= 1
            completed += 1
            return False

        session = MagicMock()
        session.__aenter__ = AsyncMock(side_effect=enter)
        session.__aexit__ = AsyncMock(side_effect=exit_session)
        return session

    with (
        patch("src.utils.PROXY_SERVER", "socks5://proxy.test:1080"),
        patch("src.utils._browser_slots", asyncio.Semaphore(2)),
        patch("src.utils.InvisiblePlaywright", side_effect=gated_launcher),
    ):
        await asyncio.gather(*(drain_browser() for _ in range(6)))

    assert completed == 6  # noqa: PLR2004
    assert peak == 2  # noqa: PLR2004
