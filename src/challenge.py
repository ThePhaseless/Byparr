import time
from asyncio import Future, sleep, timeout
from contextlib import suppress

from invisible_playwright.async_api import Error as PlaywrightError
from invisible_playwright.async_api import TimeoutError as PlaywrightTimeoutError
from playwright.async_api import FloatRect, Page

from src.utils import TimeoutTimer, logger

__all__ = [
    "CF_INTERSTITIAL_SELECTOR",
    "challenge_present",
    "solve_challenge",
]

CF_INTERSTITIAL_SELECTOR = (
    'script[src*="/cdn-cgi/challenge-platform/"][src*="/orchestrate/"], '
    '#challenge-form[action*="__cf_chl_"]'
)
POLL_INTERVAL = 0.25
CLICK_SETTLE = 1.5
CLICK_COOLDOWN = 4
PROBE_INTERVAL = 0.5
TOKEN_READ_TIMEOUT = 1000
BOX_READ_TIMEOUT = 1000
CHECKBOX_INSET = 25
TURNSTILE_INPUT = 'input[name="cf-turnstile-response"]'
WIDGET_ANCESTOR_DEPTHS = (1, 2, 3, 4)
WIDGET_MIN_WIDTH = 40
WIDGET_MIN_HEIGHT = 20
WIDGET_MAX_HEIGHT = 120


async def challenge_present(page: Page) -> bool:
    """Report whether the Cloudflare interstitial is up."""
    try:
        return await page.locator(CF_INTERSTITIAL_SELECTOR).count() > 0
    except PlaywrightError as exc:
        return "Execution context was destroyed" not in str(exc)


async def widget_box(page: Page) -> FloatRect | None:
    """Measure the widget container with locators; running page scripts resets the challenge."""
    for depth in WIDGET_ANCESTOR_DEPTHS:
        widget = page.locator(f"{TURNSTILE_INPUT} >> xpath=ancestor::div[{depth}]")
        with suppress(PlaywrightError, PlaywrightTimeoutError):
            if await widget.count() == 0:
                continue
            box = await widget.first.bounding_box(timeout=BOX_READ_TIMEOUT)
            if (
                box
                and box["width"] > WIDGET_MIN_WIDTH
                and WIDGET_MIN_HEIGHT < box["height"] < WIDGET_MAX_HEIGHT
            ):
                return box
    return None


async def click_checkbox(page: Page) -> bool:
    """Click the checkbox through its container, leaving its closed shadow root alone."""
    box = await widget_box(page)
    if box is None:
        return False
    await page.mouse.move(box["x"] + CHECKBOX_INSET, box["y"] + box["height"] / 2)
    try:
        await page.mouse.down()
    except PlaywrightError:
        await page.mouse.up()
        raise
    await page.mouse.up()
    return True


async def checkbox_already_answered(page: Page) -> bool:
    """Report whether Turnstile has already filled in its response token."""
    token = page.locator(TURNSTILE_INPUT)
    with suppress(PlaywrightError, PlaywrightTimeoutError):
        if await token.count() > 0:
            return bool(await token.first.input_value(timeout=TOKEN_READ_TIMEOUT))
    return False


async def challenge_is_gone(page: Page) -> bool:
    """Confirm the interstitial is really gone and not just between navigations."""
    if await challenge_present(page):
        return False
    await sleep(POLL_INTERVAL)
    return not await challenge_present(page)


async def solve_challenge(page: Page, timer: TimeoutTimer, download: Future) -> bool:
    """Click the interstitial away; False means it turned into a download instead."""
    logger.info("Challenge detected, waiting for it to clear...")
    clicks = 0
    next_click = 0.0
    async with timeout(timer.remaining()):
        while not await challenge_is_gone(page):
            if download.done():
                return False
            if time.perf_counter() >= next_click:
                landed = False
                with suppress(PlaywrightError, PlaywrightTimeoutError):
                    landed = not await checkbox_already_answered(
                        page
                    ) and await click_checkbox(page)
                if landed:
                    clicks += 1
                    logger.info("Clicked the challenge checkbox (attempt %d).", clicks)
                next_click = time.perf_counter() + (
                    CLICK_COOLDOWN if landed else PROBE_INTERVAL
                )
            await sleep(POLL_INTERVAL)

    logger.debug("Challenge cleared.")
    if clicks:
        await sleep(min(CLICK_SETTLE, timer.remaining()))
    return True
