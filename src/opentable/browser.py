"""Playwright browser initialization with anti-detection measures."""

from __future__ import annotations

import asyncio
import logging
import random
from pathlib import Path
from typing import Optional

from playwright.async_api import Browser, BrowserContext, Page, async_playwright

logger = logging.getLogger(__name__)

# Realistic recent Firefox user-agent
_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64; rv:134.0) Gecko/20100101 Firefox/134.0"
)


class BrowserManager:
    """Manages a Playwright Firefox browser instance with stealth configuration."""

    def __init__(self, headless: bool = True) -> None:
        self.headless = headless
        self._playwright = None
        self._browser: Optional[Browser] = None
        self._context: Optional[BrowserContext] = None

    async def start(self, storage_state: Optional[str] = None) -> BrowserContext:
        """Launch Firefox browser and create a context with anti-detection settings.

        Args:
            storage_state: Optional path to a JSON file containing saved
                browser state (cookies, localStorage).  If the file exists
                the context is initialised from it, effectively restoring a
                previous login session.
        """
        logger.info("Starting Playwright Firefox browser (headless=%s)", self.headless)

        self._playwright = await async_playwright().start()
        logger.debug("Playwright engine started")
        self._browser = await self._playwright.firefox.launch(
            headless=self.headless,
            firefox_user_prefs={
                # Disable telemetry and update checks
                "toolkit.telemetry.enabled": False,
                "app.update.enabled": False,
                "datareporting.healthreport.uploadEnabled": False,
                # Disable tracking protection that might interfere
                "privacy.trackingprotection.enabled": False,
                # Standard rendering settings
                "dom.webdriver.enabled": False,
            },
        )
        logger.info("Firefox launched (pid unknown in async API)")

        context_kwargs: dict = {
            "viewport": {"width": 1920, "height": 1080},
            "user_agent": _USER_AGENT,
            "locale": "en-US",
            "timezone_id": "America/Chicago",
            "java_script_enabled": True,
        }

        # Restore session state if a valid file is provided
        if storage_state and Path(storage_state).is_file():
            context_kwargs["storage_state"] = storage_state
            logger.info("Restoring browser session from %s", storage_state)
        elif storage_state:
            logger.info("No saved session file at %s — starting fresh", storage_state)
        else:
            logger.info("No session path provided — starting fresh context")

        self._context = await self._browser.new_context(**context_kwargs)

        # Remove the webdriver flag
        await self._context.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', {
                get: () => undefined
            });
        """)

        logger.info(
            "Browser context created: viewport=1920×1080, locale=en-US, "
            "tz=America/Chicago, ua=%s",
            _USER_AGENT[:60] + "…",
        )
        return self._context

    async def new_page(self) -> Page:
        """Create a new page in the current browser context."""
        if not self._context:
            await self.start()
        assert self._context is not None
        page = await self._context.new_page()
        return page

    async def save_session(self, path: str) -> None:
        """Persist the current browser context state (cookies, localStorage).

        The saved JSON file can be passed to ``start(storage_state=…)`` on
        the next run to restore the session without re-authenticating.
        """
        if not self._context:
            logger.warning("No browser context — cannot save session")
            return
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        await self._context.storage_state(path=path)
        logger.info("Browser session saved to %s", path)

    async def stop(self) -> None:
        """Shut down the browser and Playwright."""
        if self._context:
            await self._context.close()
            self._context = None
        if self._browser:
            await self._browser.close()
            self._browser = None
        if self._playwright:
            await self._playwright.stop()
            self._playwright = None
        logger.info("Browser shut down")


async def navigate_with_retry(
    page: Page,
    url: str,
    *,
    wait_until: str = "domcontentloaded",
    retries: int = 3,
    timeout: int = 45000,
) -> None:
    """Navigate to a URL with retry logic and exponential backoff.

    Falls back from domcontentloaded → commit on repeated failures.
    """
    last_error: Optional[Exception] = None

    import time as _time
    _t0 = _time.monotonic()
    logger.info("navigate_with_retry: %s (retries=%d, timeout=%d ms, wait=%s)",
                url, retries, timeout, wait_until)

    for attempt in range(1, retries + 1):
        try:
            # On the last retry, use the most lenient wait condition
            wu = "commit" if attempt == retries else wait_until
            _step_t = _time.monotonic()
            await page.goto(url, wait_until=wu, timeout=timeout)
            elapsed = _time.monotonic() - _step_t
            if attempt > 1:
                logger.info("Navigation succeeded on attempt %d in %.1f s", attempt, elapsed)
            else:
                logger.debug("Navigation completed in %.1f s", elapsed)
            return
        except Exception as exc:
            last_error = exc
            logger.warning(
                "Navigation to %s failed (attempt %d/%d, %.1f s): %s",
                url, attempt, retries, _time.monotonic() - _t0, exc,
            )
            if attempt < retries:
                backoff = 2 ** attempt + random.uniform(0, 1)
                logger.info("Retrying in %.1f seconds…", backoff)
                await asyncio.sleep(backoff)

    total = _time.monotonic() - _t0
    logger.error("All %d navigation attempts failed after %.1f s total", retries, total)
    raise last_error  # type: ignore[misc]
