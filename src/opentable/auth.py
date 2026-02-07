"""OpenTable login and session management — passwordless OTP flow.

OpenTable no longer supports email+password login. Instead it uses a
passwordless flow where a one-time verification code is sent to the
user's email.  This module automates that flow end-to-end:

1. Navigate directly to the OpenTable authentication page.
2. Switch to "Use email instead" (the default is phone).
3. Enter the user's email and submit.
4. Retrieve the verification code from the user's inbox via IMAP.
5. Enter the code and verify login.

Session persistence (Playwright persistent context) allows subsequent
runs to skip the login entirely when the cookies are still valid.
"""

from __future__ import annotations

import logging

from playwright.async_api import Page

from ..config import OpenTableCredentials
from ..imap_otp import clear_existing_otp_emails, fetch_otp_from_email
from .browser import navigate_with_retry

logger = logging.getLogger(__name__)

HOME_URL = "https://www.opentable.com"
AUTH_START_URL = (
    "https://www.opentable.com/authenticate/start"
    "?isPopup=false"
    "&ra=https://www.opentable.com/user/dining-dashboard"
    "&origin=dining_dashboard"
)
DINING_DASHBOARD_URL = "https://www.opentable.com/user/dining-dashboard"


# ── Public API ────────────────────────────────────────────────────────


async def ensure_logged_in(page: Page, credentials: OpenTableCredentials) -> bool:
    """Ensure the user is logged in, performing the OTP flow if necessary."""
    logger.info("ensure_logged_in: checking current session…")
    if await is_logged_in(page):
        logger.info("ensure_logged_in: existing session is valid — no login needed")
        return True
    logger.info("ensure_logged_in: session expired or not found — starting login flow")
    return await login(page, credentials)


async def is_logged_in(page: Page) -> bool:
    """Check if the current browser session is authenticated.

    Navigates to the OpenTable home page and looks for account-related
    elements that only appear when logged in.
    """
    logger.info("Checking login status")
    await navigate_with_retry(page, HOME_URL)
    await page.wait_for_timeout(3000)

    # A logged-in user will NOT see the "Sign in" button in the header.
    # If "Sign in" is present, we are NOT logged in.
    sign_in_btn = page.locator(
        '[data-test="header-sign-in-button"], '
        'button:has-text("Sign in")'
    )
    if await sign_in_btn.count() > 0 and await sign_in_btn.first.is_visible():
        logger.info("User is NOT logged in (Sign in button visible)")
        return False

    # Positive indicators of being logged in
    indicators = [
        '[data-test="user-profile"]',
        '[data-test="account-button"]',
        'button[aria-label*="account" i]',
        'a[href*="/my/profile"]',
        'a[href*="/user/profile"]',
        'a[href*="/user/dining-dashboard"]',
        'button:has-text("My Profile")',
        'img[alt*="avatar" i]',
    ]

    for selector in indicators:
        try:
            if await page.locator(selector).count() > 0:
                logger.info("User appears to be logged in (matched: %s)", selector)
                return True
        except Exception:
            continue

    logger.info("User does not appear to be logged in")
    return False


# ── Login flow ────────────────────────────────────────────────────────


async def login(page: Page, credentials: OpenTableCredentials) -> bool:
    """Log into OpenTable using the passwordless email verification flow.

    Returns True on success, False on failure.
    """
    logger.info("=" * 40)
    logger.info("LOGIN FLOW: starting for %s", credentials.email)
    logger.info("  IMAP host: %s | IMAP user: %s", credentials.imap_host, credentials.imap_user)

    # ── 1. Clear old OTP emails so we only pick up the fresh one ────
    logger.info("[Login 1/10] Clearing old OTP emails from inbox")
    clear_existing_otp_emails(
        credentials.imap_host,
        credentials.imap_user,
        credentials.imap_password,
    )

    # ── 2. Navigate directly to the authentication page ─────────────
    #   Going via the homepage "Sign in" button opens a modal with an
    #   iframe, which is fragile.  Direct navigation is more reliable.
    logger.info("[Login 2/10] Navigating to auth page: %s", AUTH_START_URL)
    await navigate_with_retry(page, AUTH_START_URL)
    await page.wait_for_timeout(3000)
    logger.info("[Login 2/10] Auth page loaded — URL: %s", page.url)

    # ── 3. Switch to email login if phone input is shown first ──────
    logger.info("[Login 3/10] Switching to email login (if needed)")
    await _switch_to_email_login(page)

    # ── 4. Enter email address ──────────────────────────────────────
    logger.info("[Login 4/10] Entering email address")
    email_filled = await _fill_email(page, credentials.email)
    if not email_filled:
        logger.error("[Login 4/10] FAILED — could not find email input")
        return False

    # ── 5. Submit the email form ────────────────────────────────────
    logger.info("[Login 5/10] Submitting email form")
    await _submit_form(page)

    # ── 6. Wait for OTP page to load ────────────────────────────────
    logger.info("[Login 6/10] Waiting for OTP input page (up to 15 s)")
    otp_input_sel = (
        '[data-test="verification-code-input"], '
        'input[name="emailVerificationCode"], '
        'input[inputmode="numeric"]'
    )
    try:
        await page.locator(otp_input_sel).first.wait_for(
            state="visible", timeout=15_000
        )
        logger.info("[Login 6/10] OTP input page loaded — URL: %s", page.url)
    except Exception:
        logger.error("[Login 6/10] OTP input page did NOT appear within 15 s (URL: %s)", page.url)
        return False

    # ── 7. Retrieve OTP from inbox via IMAP ─────────────────────────
    logger.info("[Login 7/10] Polling IMAP for OTP email…")
    otp = fetch_otp_from_email(
        credentials.imap_host,
        credentials.imap_user,
        credentials.imap_password,
    )

    if not otp:
        logger.error("[Login 7/10] FAILED — OTP email not received within timeout")
        return False

    logger.info("[Login 7/10] OTP code retrieved: %s", otp)

    # ── 8. Enter the OTP code ───────────────────────────────────────
    logger.info("[Login 8/10] Entering OTP code into form")
    otp_entered = await _enter_otp(page, otp)
    if not otp_entered:
        logger.error("[Login 8/10] FAILED — could not enter OTP on page")
        return False

    # ── 9. Submit OTP (the Continue button becomes enabled after entry)
    logger.info("[Login 9/10] Submitting OTP verification")
    await page.wait_for_timeout(1000)
    await _submit_otp_if_needed(page)

    # ── 10. Verify login succeeded ──────────────────────────────────
    logger.info("[Login 10/10] Verifying login success (waiting for redirect)")
    result = await _verify_login_success(page)
    if result:
        logger.info("LOGIN FLOW: ✅ Success — now at %s", page.url)
    else:
        logger.error("LOGIN FLOW: ❌ Failed — still at %s", page.url)
    return result


# ── Internal helpers ──────────────────────────────────────────────────


async def _switch_to_email_login(page: Page) -> None:
    """Click 'Use email instead' if present (phone is the default)."""
    email_link = page.locator(
        'button:has-text("Use email instead"), '
        'a:has-text("Use email instead"), '
        'button:has-text("use email"), '
        'a:has-text("use email")'
    )
    if await email_link.count() > 0:
        await email_link.first.click()
        logger.info("Clicked 'Use email instead' — switching from phone to email login")
        await page.wait_for_timeout(2000)
    else:
        logger.debug("'Use email instead' link not found — email input may already be shown")


async def _fill_email(page: Page, email_address: str) -> bool:
    """Find the email input and fill it."""
    email_input = page.locator(
        '[data-test="email-input"], '
        'input[type="email"], '
        'input[name="email"], '
        'input[placeholder*="email" i], '
        'input[aria-label*="email" i]'
    )

    try:
        await email_input.first.wait_for(state="visible", timeout=10_000)
    except Exception:
        logger.error("Email input not found on authentication page (URL: %s)", page.url)
        return False

    await email_input.first.fill(email_address)
    logger.info("Entered email: %s", email_address)
    return True


async def _submit_form(page: Page) -> None:
    """Submit the current form (Continue / Send / Next / Enter)."""
    submit_btn = page.locator(
        '[data-test="continue-button"], '
        'button[type="submit"], '
        'button:has-text("Continue"), '
        'button:has-text("Send"), '
        'button:has-text("Next")'
    )
    if await submit_btn.count() > 0:
        await submit_btn.first.click()
        logger.info("Submitted form")
    else:
        # Fall back to pressing Enter on the focused element
        await page.keyboard.press("Enter")
        logger.info("Pressed Enter to submit form")


async def _enter_otp(page: Page, otp: str) -> bool:
    """Enter the OTP code into the verification input.

    Returns True if the code was entered, False otherwise.
    """
    # Strategy 1: Look for the specific OpenTable verification code input
    code_input = page.locator(
        '[data-test="verification-code-input"], '
        'input[name="emailVerificationCode"], '
        'input[inputmode="numeric"], '
        'input[name*="code" i], '
        'input[name*="otp" i], '
        'input[placeholder*="code" i], '
        'input[aria-label*="code" i], '
        'input[aria-label*="verification" i], '
        'input[autocomplete="one-time-code"]'
    )

    if await code_input.count() > 0:
        logger.info("Found OTP input field — filling")
        await code_input.first.fill(otp)
        return True

    # Strategy 2: Individual digit inputs (some OTP UIs use one box per digit)
    digit_inputs = page.locator(
        'input[type="tel"][maxlength="1"], '
        'input[type="text"][maxlength="1"], '
        'input[type="number"][maxlength="1"]'
    )

    digit_count = await digit_inputs.count()
    if digit_count >= len(otp):
        logger.info("Found %d individual OTP digit inputs — filling", digit_count)
        for i, char in enumerate(otp):
            if i < digit_count:
                await digit_inputs.nth(i).fill(char)
                await page.wait_for_timeout(100)
        return True

    # Strategy 3: Type via keyboard into whatever is focused
    logger.info("No explicit OTP input found — typing code via keyboard")
    await page.keyboard.type(otp, delay=150)
    return True


async def _submit_otp_if_needed(page: Page) -> None:
    """Click Continue / Verify if the form didn't auto-submit.

    OpenTable may auto-submit after all digits are entered — in that case
    we detect the URL change and skip clicking.
    """
    # Give auto-submit a moment to kick in
    await page.wait_for_timeout(3000)

    # Check if we've already left the verification page
    if "authenticate" not in page.url and "verify" not in page.url.lower():
        logger.info("Already navigated away from OTP page — auto-submit worked")
        return

    # Use targeted selectors — avoid generic "Confirm" which matches cookie banners
    submit_btn = page.locator(
        '[data-test="continue-button"], '
        'form button[type="submit"], '
        'button:has-text("Continue"):visible, '
        'button:has-text("Verify"):visible'
    )

    if await submit_btn.count() > 0:
        btn = submit_btn.first
        # Wait for the button to become enabled
        try:
            await page.wait_for_function(
                """() => {
                    const btn = document.querySelector(
                        'form button[type="submit"], [data-test="continue-button"]'
                    );
                    return btn && !btn.disabled;
                }""",
                timeout=5000,
            )
        except Exception:
            logger.debug("Submit button may still be disabled — clicking anyway")

        await btn.click()
        logger.info("Clicked submit for OTP verification")
    else:
        # No visible submit button — try pressing Enter as last resort
        logger.debug("No visible submit button found — pressing Enter")
        await page.keyboard.press("Enter")


async def _verify_login_success(page: Page) -> bool:
    """Wait for the browser to leave the authentication page."""
    try:
        await page.wait_for_url(
            lambda url: "authenticate" not in url and "verify-medium" not in url,
            timeout=20_000,
        )
        logger.info("Login successful — redirected to %s", page.url)
        return True
    except Exception:
        # Check for explicit error messages
        for selector in (
            '[data-test="error-message"]',
            ".error-message",
            '[role="alert"]',
        ):
            el = page.locator(selector)
            if await el.count() > 0:
                try:
                    error_text = await el.first.inner_text()
                    logger.error("Login failed — page error: %s", error_text)
                except Exception:
                    pass
                return False

        logger.error(
            "Login did not complete within timeout (URL: %s)", page.url
        )
        return False
