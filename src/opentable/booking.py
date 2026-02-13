"""Core booking automation for OpenTable restaurants."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Optional

from playwright.async_api import Page, TimeoutError as PlaywrightTimeout

from .browser import navigate_with_retry
from .reservations import verify_upcoming_reservation

# TYPE_CHECKING avoids circular imports at runtime
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from ..config import OpenTableCredentials

logger = logging.getLogger(__name__)

# Default screenshot directory (inside the mounted data volume)
SCREENSHOT_DIR = Path("data/screenshots")


@dataclass
class BookingResult:
    """Result of a booking attempt."""

    success: bool
    restaurant: str
    booking_date: date
    booking_time: Optional[str] = None
    party_size: int = 2
    confirmation_id: Optional[str] = None
    error: Optional[str] = None
    screenshot_path: Optional[str] = None  # path to debug screenshot on failure


@dataclass(frozen=True)
class BookingSummary:
    """Best-effort summary of the reservation currently shown on the page."""

    restaurant: str
    month: int
    day: int
    time_24: str
    party_size: Optional[int] = None


# ── Screenshot helper ─────────────────────────────────────────────────


async def _save_debug_screenshot(
    page: Page,
    label: str,
    restaurant: str = "",
    target_date: Optional[date] = None,
) -> str:
    """Save a full-page screenshot for post-mortem debugging.

    Returns the path to the saved screenshot.
    """
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_label = re.sub(r"[^a-zA-Z0-9_-]", "_", label)
    date_part = target_date.isoformat() if target_date else "nodate"
    filename = f"{timestamp}_{safe_label}_{date_part}.png"
    path = SCREENSHOT_DIR / filename

    try:
        await page.screenshot(path=str(path), full_page=True)
        logger.info("Debug screenshot saved: %s", path)
    except Exception:
        logger.exception("Failed to save screenshot to %s", path)

    return str(path)


# ── Time format helpers ───────────────────────────────────────────────


def _to_12h(time_24: str) -> str:
    """Convert '17:30' → '5:30 PM'."""
    hour, minute = map(int, time_24.split(":"))
    ampm = "AM" if hour < 12 else "PM"
    display_hour = hour if hour <= 12 else hour - 12
    if display_hour == 0:
        display_hour = 12
    return f"{display_hour}:{minute:02d} {ampm}"


def _normalize_for_match(s: str) -> str:
    """Normalize a string for fuzzy matching across OT UI variants.

    Examples:
      - "Rolf & Daughters" vs "Rolf and Daughters"
    """
    s = s.lower().strip()
    s = s.replace("&", "and")
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _names_match(expected: str, actual: str) -> bool:
    e = _normalize_for_match(expected)
    a = _normalize_for_match(actual)
    return bool(e) and bool(a) and (e in a or a in e)


def _parse_month_name(month_str: str) -> Optional[int]:
    for fmt in ("%B", "%b"):
        try:
            return datetime.strptime(month_str, fmt).month
        except ValueError:
            continue
    return None


def _parse_booking_summary_from_text(text: str) -> Optional[BookingSummary]:
    """Extract the primary booking summary from page text (best-effort).

    We intentionally avoid naïve substring checks on the whole page because OT
    pages can contain other restaurant names (e.g. "Your dining history").
    Instead we look for a block that contains a restaurant-looking line with
    nearby date + time (+ optional party size).
    """
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return None

    date_re = re.compile(
        r"(Mon|Tue|Wed|Thu|Fri|Sat|Sun)\w*,?\s+(\w+)\s+(\d{1,2})",
        re.IGNORECASE,
    )
    time_re = re.compile(r"(\d{1,2}:\d{2}\s*[AP]M)", re.IGNORECASE)
    party_re = re.compile(r"\b(\d{1,2})\s+people\b|\b(\d{1,2})\s+person\b", re.IGNORECASE)

    # Normalize-based skips to handle curly apostrophes and other punctuation.
    skip_norm = {
        "you re almost done",
        "reservation confirmed",
        "available seating options",
        "diner details",
        "your details",
        "open table regulars",
        "what to know before you go",
        "important dining information",
        "who s going",
    }

    def _is_plausible_restaurant_line(line: str) -> bool:
        if len(line) < 3:
            return False
        if re.fullmatch(r"\d{1,2}", line):
            return False
        if date_re.search(line) or time_re.search(line):
            return False
        if party_re.search(line):
            return False
        norm = _normalize_for_match(line)
        if not norm:
            return False
        if norm in skip_norm:
            return False
        return True

    # Strategy: find the first date+time block near the top, then read the
    # restaurant line immediately above it (skipping headers).
    max_i = min(len(lines), 120)
    for i in range(max_i):
        dm = date_re.search(lines[i])
        if not dm:
            continue

        month = _parse_month_name(dm.group(2))
        if not month:
            continue
        day = int(dm.group(3))

        tm = None
        tm_idx = i
        for j in range(i, min(i + 8, max_i)):
            tm = time_re.search(lines[j])
            if tm:
                tm_idx = j
                break
        if not tm:
            continue

        time_24 = _parse_slot_text_to_24h(tm.group(1))

        # Party size is often nearby; search around the date/time lines.
        window_text = "\n".join(lines[max(0, i - 6) : min(len(lines), tm_idx + 10)])
        pm = party_re.search(window_text)
        party_size: Optional[int] = None
        if pm:
            party_size = int(pm.group(1) or pm.group(2))  # type: ignore[arg-type]

        restaurant = ""
        for k in range(i - 1, max(i - 14, -1), -1):
            cand = lines[k]
            if _is_plausible_restaurant_line(cand):
                restaurant = cand
                break

        if not restaurant:
            continue

        return BookingSummary(
            restaurant=restaurant,
            month=month,
            day=day,
            time_24=time_24,
            party_size=party_size,
        )

    return None


async def _extract_booking_summary(page: Page) -> Optional[BookingSummary]:
    """Extract booking summary from the current page."""
    for selector in ("main, [role='main']", "body"):
        try:
            loc = page.locator(selector).first
            if await loc.count() == 0:
                continue
            txt = await loc.inner_text()
            summary = _parse_booking_summary_from_text(txt)
            if summary:
                return summary
        except Exception:
            continue
    return None


async def _validate_booking_target(
    page: Page,
    expected_restaurant: str,
    expected_date: date,
    expected_time_24: str,
    expected_party_size: int,
    *,
    debug_restaurant: str,
    debug_date: date,
    label: str,
) -> tuple[bool, Optional[str], Optional[str]]:
    """Fail-safe validation before clicking the final confirmation button.

    Returns: (ok, error_message, screenshot_path)
    """
    summary = await _extract_booking_summary(page)
    if not summary:
        screenshot = await _save_debug_screenshot(
            page, f"{label}_no_summary", debug_restaurant, debug_date
        )
        return (
            False,
            "Refusing to confirm — could not extract booking summary from page "
            "(to prevent booking the wrong restaurant/date).",
            screenshot,
        )

    mismatches: list[str] = []
    if not _names_match(expected_restaurant, summary.restaurant):
        mismatches.append(
            f"restaurant expected {expected_restaurant!r} got {summary.restaurant!r}"
        )

    if (summary.month, summary.day) != (expected_date.month, expected_date.day):
        got_md = f"{summary.month:02d}-{summary.day:02d}"
        exp_md = f"{expected_date.month:02d}-{expected_date.day:02d}"
        mismatches.append(f"date expected {exp_md} got {got_md}")

    if summary.time_24 != expected_time_24:
        mismatches.append(
            f"time expected {expected_time_24} got {summary.time_24}"
        )

    # Party size isn't always present in our parsed block; only enforce if we got one.
    if summary.party_size is not None and summary.party_size != expected_party_size:
        mismatches.append(
            f"party expected {expected_party_size} got {summary.party_size}"
        )

    if mismatches:
        screenshot = await _save_debug_screenshot(
            page, f"{label}_mismatch", debug_restaurant, debug_date
        )
        return (
            False,
            "Refusing to confirm — booking target mismatch: " + "; ".join(mismatches),
            screenshot,
        )

    return True, None, None


# ── URL builder ───────────────────────────────────────────────────────


def _build_search_url(
    restaurant_url: str, target_date: date, time_slot: str, party_size: int
) -> str:
    """Build an OpenTable URL with date/time/party pre-filled as query params."""
    return (
        f"{restaurant_url}"
        f"?dateTime={target_date.isoformat()}T{time_slot}"
        f"&covers={party_size}"
        "&language=en-US"
    )


# ── Page state classification ─────────────────────────────────────────


async def _classify_page_state(page: Page) -> str:
    """Classify the reservation widget state on the current page.

    Returns one of:
        ``"beyond_window"`` – date is beyond the restaurant's advance booking window
        ``"sold_out"``      – within window but no online availability
        ``"available"``     – time slots are shown / selectable
    """
    async def _read_body() -> str:
        body_raw = (await page.inner_text("body")).lower()
        return re.sub(r"\s+", " ", body_raw).strip()

    body = await _read_body()

    # OpenTable uses a curly apostrophe (U+2019), so we match a substring
    # that avoids the apostrophe character entirely.
    if "t take online reservations that far in advance" in body:
        logger.info("Page state: BEYOND_WINDOW — date is past the booking window")
        return "beyond_window"
    # SOLD_OUT banner (target restaurant). OpenTable sometimes also renders
    # recommended restaurants with their own slot lists on the same page, so
    # we must treat this banner as authoritative.
    if (
        "no online availability within" in body
        or re.search(r"at the moment,?\s+there.?s\s+no online availability", body)
    ):
        logger.info("Page state: SOLD_OUT — no online availability at this time")
        return "sold_out"

    # Look for actual time slot buttons.  The <ul> container can render
    # before the <button> children, so we may need to wait briefly.
    actual_time_slots = await _count_real_slot_buttons(page)

    if actual_time_slots > 0:
        logger.info("Page state: AVAILABLE — %d bookable slot button(s)", actual_time_slots)
        return "available"

    # Container exists but 0 buttons?  Likely a race — wait and retry once.
    slot_list = page.locator('[aria-label="Available time slots"]')
    slot_list_count = await slot_list.count()
    if slot_list_count > 0:
        logger.info(
            "Slot list container found (%d) but 0 buttons — waiting 5 s for JS render…",
            slot_list_count,
        )
        await page.wait_for_timeout(5000)

        # Re-check SOLD_OUT / BEYOND_WINDOW banners after JS render completes.
        body = await _read_body()
        if "t take online reservations that far in advance" in body:
            logger.info("Page state: BEYOND_WINDOW — date is past the booking window")
            return "beyond_window"
        if (
            "no online availability within" in body
            or re.search(r"at the moment,?\s+there.?s\s+no online availability", body)
        ):
            logger.info("Page state: SOLD_OUT — no online availability at this time")
            return "sold_out"

        actual_time_slots = await _count_real_slot_buttons(page)
        if actual_time_slots > 0:
            logger.info("Page state: AVAILABLE — %d bookable slot button(s) after retry", actual_time_slots)
            return "available"
        logger.info("Page state: SOLD_OUT — container present but still 0 bookable buttons after retry")
        return "sold_out"

    # No error text AND no slots — unknown state, assume available
    logger.info(
        "Page state: AVAILABLE (inferred) — no error markers and no slot container "
        "(waiting 2 s and re-checking for sold-out banners)"
    )
    await page.wait_for_timeout(2000)

    body = await _read_body()
    if "t take online reservations that far in advance" in body:
        logger.info("Page state: BEYOND_WINDOW — date is past the booking window")
        return "beyond_window"
    if (
        "no online availability within" in body
        or re.search(r"at the moment,?\s+there.?s\s+no online availability", body)
    ):
        logger.info("Page state: SOLD_OUT — no online availability at this time")
        return "sold_out"

    # If slots/widgets appeared during the wait, classify again.
    actual_time_slots = await _count_real_slot_buttons(page)
    if actual_time_slots > 0:
        logger.info("Page state: AVAILABLE — %d bookable slot button(s) after re-check", actual_time_slots)
        return "available"

    slot_list_count = await slot_list.count()
    if slot_list_count > 0:
        logger.info("Page state: SOLD_OUT — slot container present but no bookable slots")
        return "sold_out"

    logger.info("Page state: AVAILABLE (inferred) — still no markers/slots after re-check")
    return "available"


async def _count_real_slot_buttons(page: Page) -> int:
    """Count bookable time-slot elements, excluding Notify/Alert buttons.

    IMPORTANT: OpenTable renders time slots as ``<a role="button">``
    elements, NOT ``<button>`` elements.  The only ``<button>`` inside
    the slot list is typically "Priority notify".  We therefore target
    ``a[role="button"]`` primarily, with ``button`` as a fallback.
    """
    # Use both <a role="button"> (primary) and <button> (fallback)
    btns = page.locator(
        # ── <a> link-buttons (how OpenTable actually renders slots) ──
        '[aria-label="Available time slots"] a[role="button"], '
        'a[aria-label*="Select table type for reservation at"], '
        'a[aria-label*="Reserve table at"], '
        # ── <button> fallback (in case OT ever changes back) ──
        'button[data-testid="time-slot"], '
        '[aria-label="Available time slots"] button:has-text("PM"), '
        '[aria-label="Available time slots"] button:has-text("AM")'
    )
    raw = await btns.count()
    good = 0
    for i in range(min(raw, 30)):
        try:
            txt = (await btns.nth(i).inner_text()).strip().lower()
            if "notify" not in txt and "alert" not in txt and "waitlist" not in txt:
                good += 1
        except Exception:
            pass

    slot_list = page.locator('[aria-label="Available time slots"]')
    sl_count = await slot_list.count()
    logger.info("_count_real_slot_buttons: raw=%d, good=%d (slot_list containers=%d)", raw, good, sl_count)
    return good


# ── Main booking function ─────────────────────────────────────────────


async def attempt_booking(
    page: Page,
    restaurant_url: str,
    restaurant_name: str,
    target_date: date,
    time_preferences: list[str],
    party_size: int = 2,
    dry_run: bool = False,
    seating_preference: str = "",
    credentials: Optional["OpenTableCredentials"] = None,
) -> BookingResult:
    """Attempt to book a reservation at the given restaurant.

    Navigates to the restaurant page ONCE, then scans for all available
    time slots and clicks the first one matching the preference order.
    This avoids multiple page loads and is much faster at midnight.

    Args:
        page: Authenticated Playwright page.
        restaurant_url: Full URL of the restaurant on OpenTable.
        restaurant_name: Human-readable restaurant name.
        target_date: The date to book.
        time_preferences: Ordered list of preferred times (e.g. ["17:30", "19:00"]).
        party_size: Number of guests.
        dry_run: If True, stop before final confirmation.
        seating_preference: Preferred seating type (e.g. "Bar Seating", "Patio").
            If empty, the first available option is selected.
        credentials: OpenTable credentials (phone number, credit card info).

    Returns:
        BookingResult with success status and details.
    """
    import time as _time
    _t0 = _time.monotonic()

    logger.info("=" * 50)
    logger.info("BOOKING ATTEMPT: %s on %s for %d guest(s)", restaurant_name, target_date, party_size)
    logger.info("  Time preferences (in order): %s", time_preferences)
    logger.info("  Seating preference: %s", seating_preference or "(any)")
    logger.info("  Dry run: %s", dry_run)

    # ── Step 1: Navigate to restaurant page (single load) ─────────
    # Use the first preferred time for the initial URL — OpenTable will
    # show all nearby available slots (within ±2.5 hours).
    search_url = _build_search_url(restaurant_url, target_date, time_preferences[0], party_size)
    logger.info("[Step 1/9] Navigating to search URL: %s", search_url)
    _step_t = _time.monotonic()

    try:
        await navigate_with_retry(page, search_url)
    except Exception as e:
        logger.error("[Step 1] Navigation FAILED after %.1f s: %s", _time.monotonic() - _step_t, e)
        screenshot = await _save_debug_screenshot(
            page, "navigation_failed", restaurant_name, target_date
        )
        return BookingResult(
            success=False,
            restaurant=restaurant_name,
            booking_date=target_date,
            party_size=party_size,
            error=f"Failed to navigate to restaurant page: {e}",
            screenshot_path=screenshot,
        )

    logger.info("[Step 1] Page loaded in %.1f s — waiting for JS render", _time.monotonic() - _step_t)
    await page.wait_for_timeout(3000)

    # Wait for time slot elements to render (they load asynchronously).
    # Time slots are <a role="button"> inside <ul aria-label="Available time slots">.
    # Wait for actual <a> slot elements or error text.
    try:
        await page.wait_for_selector(
            '[aria-label="Available time slots"] a[role="button"], '
            'a[aria-label*="Select table type for reservation at"], '
            'a[aria-label*="Reserve table at"], '
            'text="no online availability within", '
            'text="t take online reservations that far in advance", '
            'button[data-testid="time-slot"]',
            timeout=8000,
        )
        logger.info("[Step 1] Time slot / status elements detected")
    except Exception:
        logger.debug("[Step 1] No time slot elements appeared within 8 s")

    # ── Step 2: Classify page state ───────────────────────────────
    logger.info("[Step 2/9] Classifying page state")
    page_state = await _classify_page_state(page)
    logger.info("[Step 2] Page state: %s", page_state)

    if page_state == "beyond_window":
        msg = f"Date {target_date} is beyond the restaurant's booking window"
        logger.warning(msg)
        screenshot = await _save_debug_screenshot(
            page, "beyond_window", restaurant_name, target_date
        )
        return BookingResult(
            success=False,
            restaurant=restaurant_name,
            booking_date=target_date,
            party_size=party_size,
            error=msg,
            screenshot_path=screenshot,
        )

    if page_state == "sold_out":
        msg = f"No online availability for {target_date}"
        logger.warning(msg)
        screenshot = await _save_debug_screenshot(
            page, "sold_out", restaurant_name, target_date
        )
        return BookingResult(
            success=False,
            restaurant=restaurant_name,
            booking_date=target_date,
            party_size=party_size,
            error=msg,
            screenshot_path=screenshot,
        )

    # ── Step 3: Find and click the best available time slot ───────
    logger.info("[Step 3/9] Scanning for available time slots")
    # Take a screenshot of the available slots page for reference
    await _save_debug_screenshot(
        page, "slots_available", restaurant_name, target_date
    )

    _step_t = _time.monotonic()
    clicked_time = await _click_best_time_slot(page, time_preferences, target_date, restaurant_name)

    if not clicked_time:
        msg = "No matching time slot buttons found on page"
        logger.warning("[Step 3] %s (scanned in %.1f s)", msg, _time.monotonic() - _step_t)
        screenshot = await _save_debug_screenshot(
            page, "no_matching_slots", restaurant_name, target_date
        )
        return BookingResult(
            success=False,
            restaurant=restaurant_name,
            booking_date=target_date,
            party_size=party_size,
            error=msg,
            screenshot_path=screenshot,
        )

    logger.info("[Step 3] Clicked time slot: %s (found in %.1f s)", clicked_time, _time.monotonic() - _step_t)

    # ── Step 4: Wait for next page (seating options or booking) ───
    logger.info("[Step 4/9] Waiting 4 s for next page to load")
    await page.wait_for_timeout(4000)
    await _save_debug_screenshot(
        page, "post_slot_click", restaurant_name, target_date
    )

    # ── Step 5: Handle seating type selection (if presented) ──────
    logger.info("[Step 5/9] Checking for seating type selection page")
    _step_t = _time.monotonic()
    seating_handled = await _handle_seating_selection(
        page, seating_preference, restaurant_name, target_date
    )
    if seating_handled:
        logger.info("[Step 5] Seating selection handled in %.1f s", _time.monotonic() - _step_t)
        await _save_debug_screenshot(
            page, "post_seating_selection", restaurant_name, target_date
        )
    else:
        logger.info("[Step 5] No seating selection step detected (%.1f s)", _time.monotonic() - _step_t)

    # ── Step 6: Fill phone number if requested ─────────────────────
    logger.info("[Step 6/10] Checking for phone number field")
    _step_t = _time.monotonic()
    phone_handled = await _fill_phone_number(page, credentials)
    if phone_handled:
        logger.info("[Step 6] Phone number filled in %.1f s", _time.monotonic() - _step_t)
    else:
        logger.info("[Step 6] No phone number field detected (%.1f s)", _time.monotonic() - _step_t)

    # ── Step 7: Handle credit card / deposit step ─────────────────
    logger.info("[Step 7/10] Checking for credit card / deposit step")
    _step_t = _time.monotonic()
    cc_handled = await _handle_credit_card_step(page, restaurant_name, target_date, credentials)
    if cc_handled:
        logger.info("[Step 7] Credit card step handled in %.1f s", _time.monotonic() - _step_t)
        await _save_debug_screenshot(
            page, "post_credit_card", restaurant_name, target_date
        )
    else:
        logger.info("[Step 7] No credit card step detected (%.1f s)", _time.monotonic() - _step_t)

    # ── Step 8: Pre-completion checkboxes ────────────────────────
    logger.info("[Step 8/12] Checking pre-completion checkboxes (terms, save card)")
    _step_t = _time.monotonic()
    checkboxes_checked = await _handle_pre_completion_checkboxes(
        page, restaurant_name, target_date
    )
    logger.info(
        "[Step 8] Checked %d pre-completion checkbox(es) in %.1f s",
        checkboxes_checked, _time.monotonic() - _step_t,
    )

    # ── Step 9: Mid-booking verification if prompted ─────────────
    logger.info("[Step 9/12] Checking for mid-booking verification prompt")
    _step_t = _time.monotonic()
    verification_handled = await _handle_mid_booking_verification(
        page, credentials
    )
    if verification_handled:
        logger.info(
            "[Step 9] Mid-booking verification handled in %.1f s",
            _time.monotonic() - _step_t,
        )
    else:
        logger.info(
            "[Step 9] No verification prompt detected (%.1f s)",
            _time.monotonic() - _step_t,
        )

    # ── Step 10: Dry run — stop before final confirmation ─────────
    if dry_run:
        elapsed = _time.monotonic() - _t0
        logger.info("[Step 10] DRY RUN — stopping before final confirmation (total %.1f s)", elapsed)
        screenshot = await _save_debug_screenshot(
            page, "dry_run_stop", restaurant_name, target_date
        )
        return BookingResult(
            success=True,
            restaurant=restaurant_name,
            booking_date=target_date,
            booking_time=clicked_time,
            party_size=party_size,
            error="dry_run",
            screenshot_path=screenshot,
        )

    # ── Step 11: Click "Complete reservation" ─────────────────────
    logger.info("[Step 11/12] Clicking 'Complete reservation' button")
    _step_t = _time.monotonic()

    # Fail-safe: verify the page's booking summary matches our intended target
    ok, err, screenshot = await _validate_booking_target(
        page,
        expected_restaurant=restaurant_name,
        expected_date=target_date,
        expected_time_24=clicked_time,
        expected_party_size=party_size,
        debug_restaurant=restaurant_name,
        debug_date=target_date,
        label="pre_confirm_validate",
    )
    if not ok:
        logger.error("[Step 11] %s", err)
        return BookingResult(
            success=False,
            restaurant=restaurant_name,
            booking_date=target_date,
            booking_time=clicked_time,
            party_size=party_size,
            error=err,
            screenshot_path=screenshot,
        )

    confirmed = await _click_complete_reservation(page, restaurant_name, target_date)

    if not confirmed:
        msg = "Could not find or click the confirmation button"
        logger.error("[Step 11] %s (%.1f s)", msg, _time.monotonic() - _step_t)
        screenshot = await _save_debug_screenshot(
            page, "confirm_button_missing", restaurant_name, target_date
        )
        return BookingResult(
            success=False,
            restaurant=restaurant_name,
            booking_date=target_date,
            booking_time=clicked_time,
            party_size=party_size,
            error=msg,
            screenshot_path=screenshot,
        )

    logger.info("[Step 11] Confirmation button clicked in %.1f s", _time.monotonic() - _step_t)

    # ── Step 12: Wait and verify success ──────────────────────────
    logger.info("[Step 12/12] Verifying booking confirmation (waiting 5 s)")
    await page.wait_for_timeout(5000)
    await _save_debug_screenshot(
        page, "post_confirm", restaurant_name, target_date
    )

    confirmation_id = await _extract_confirmation_id(page)
    page_text = await page.inner_text("body")
    page_lower = page_text.lower()

    success_indicators = [
        "reservation confirmed",
        "you're all set",
        "you\u2019re all set",  # curly apostrophe
        "booking confirmed",
        "reservation is confirmed",
        "see you",
        "confirmed",
        "confirmation",
    ]
    is_confirmed = any(ind in page_lower for ind in success_indicators)
    elapsed = _time.monotonic() - _t0

    if is_confirmed:
        logger.info(
            "🎉 BOOKING CONFIRMED in %.1f s! %s on %s at %s (confirmation: %s)",
            elapsed, restaurant_name, target_date, clicked_time, confirmation_id,
        )
        screenshot = await _save_debug_screenshot(
            page, "SUCCESS", restaurant_name, target_date
        )
        verified = await verify_upcoming_reservation(
            page,
            expected_restaurant=restaurant_name,
            expected_date=target_date,
            expected_time_24=clicked_time,
            expected_party_size=party_size,
        )
        if not verified:
            screenshot2 = await _save_debug_screenshot(
                page, "account_verify_failed", restaurant_name, target_date
            )
            return BookingResult(
                success=False,
                restaurant=restaurant_name,
                booking_date=target_date,
                booking_time=clicked_time,
                party_size=party_size,
                confirmation_id=confirmation_id,
                error=(
                    "Confirmation page looked successful, but reservation was not found "
                    "in Upcoming reservations — refusing to mark as booked."
                ),
                screenshot_path=screenshot2 or screenshot,
            )

        return BookingResult(
            success=True,
            restaurant=restaurant_name,
            booking_date=target_date,
            booking_time=clicked_time,
            party_size=party_size,
            confirmation_id=confirmation_id,
            screenshot_path=screenshot,
        )

    # Check for explicit error messages
    error_indicators = [
        "sorry",
        "unavailable",
        "no longer available",
        "error",
        "try again",
        "could not",
    ]
    has_error = any(ind in page_lower[:1000] for ind in error_indicators)

    if has_error:
        logger.warning("Booking FAILED — error text detected on page (%.1f s total)", elapsed)
        screenshot = await _save_debug_screenshot(
            page, "booking_error", restaurant_name, target_date
        )
        return BookingResult(
            success=False,
            restaurant=restaurant_name,
            booking_date=target_date,
            booking_time=clicked_time,
            party_size=party_size,
            error="Booking appeared to fail — check screenshot",
            screenshot_path=screenshot,
        )

    # Ambiguous — we clicked confirm but can't verify the outcome
    logger.warning(
        "Booking outcome UNCLEAR after %.1f s — assuming success with caution. "
        "Please verify manually.", elapsed,
    )
    screenshot = await _save_debug_screenshot(
        page, "outcome_uncertain", restaurant_name, target_date
    )
    verified = await verify_upcoming_reservation(
        page,
        expected_restaurant=restaurant_name,
        expected_date=target_date,
        expected_time_24=clicked_time,
        expected_party_size=party_size,
    )
    if verified:
        logger.info("Post-booking verify succeeded despite ambiguous confirmation page — treating as booked")
        return BookingResult(
            success=True,
            restaurant=restaurant_name,
            booking_date=target_date,
            booking_time=clicked_time,
            party_size=party_size,
            confirmation_id=confirmation_id,
            screenshot_path=screenshot,
        )

    screenshot2 = await _save_debug_screenshot(
        page, "account_verify_failed", restaurant_name, target_date
    )
    return BookingResult(
        success=False,
        restaurant=restaurant_name,
        booking_date=target_date,
        booking_time=clicked_time,
        party_size=party_size,
        confirmation_id=confirmation_id,
        error=(
            "Confirmation outcome unclear and reservation not found in Upcoming reservations — "
            "refusing to mark as booked."
        ),
        screenshot_path=screenshot2 or screenshot,
    )


# ── Time slot clicking ────────────────────────────────────────────────


async def _click_best_time_slot(
    page: Page,
    time_preferences: list[str],
    target_date: date,
    restaurant_name: str,
) -> Optional[str]:
    """Try clicking time slot elements in preference order.

    Does NOT reload the page between attempts — all slots are visible on
    the same page.

    Returns the 24h time string of the slot that was clicked, or None.

    OpenTable's DOM structure for time slots (as of 2026-02):
      <ul aria-label="Available time slots">
        <li data-testid="time-slot-0">
          <a role="button"
             aria-label="Select table type for reservation at ... at 6:00 PM on ...">
            6:00 PM
          </a>
        </li>
        ...
        <button>Priority notify</button>   ← the only <button>
      </ul>

    Time slots are ``<a role="button">`` — NOT ``<button>`` elements.
    """
    logger.info("Scanning for preferred time slots in order: %s", time_preferences)

    # ── Wait for actual time-slot <a> elements to render ──────────────
    try:
        await page.wait_for_selector(
            '[aria-label="Available time slots"] a[role="button"], '
            'a[aria-label*="Select table type for reservation at"], '
            'a[aria-label*="Reserve table at"], '
            'button[data-testid="time-slot"]',
            timeout=10000,
        )
        logger.info("Time slot elements detected on page")
    except Exception:
        logger.warning("Timed out waiting for time slot elements to appear")
        try:
            body_text = await page.inner_text("body")
            logger.debug(
                "Page body text (first 500 chars): %s",
                body_text[:500].replace("\n", " "),
            )
        except Exception:
            pass

    # ── Log all slot elements for debugging ───────────────────────────
    slot_list_count = await page.locator('[aria-label="Available time slots"]').count()
    strict_restaurant_filter = slot_list_count > 1 and bool(restaurant_name.strip())
    if strict_restaurant_filter:
        logger.warning(
            "Multiple 'Available time slots' lists detected (%d). "
            "Enabling strict restaurant filter to avoid clicking another restaurant's slot.",
            slot_list_count,
        )

    all_list_btns = page.locator(
        '[aria-label="Available time slots"] a[role="button"], '
        '[aria-label="Available time slots"] button'
    )
    list_btn_count = await all_list_btns.count()
    logger.info("  DEBUG: Found %d button(s) in 'Available time slots' list(s)", list_btn_count)
    for i in range(min(list_btn_count, 15)):
        try:
            txt = (await all_list_btns.nth(i).inner_text()).strip()
            vis = await all_list_btns.nth(i).is_visible()
            logger.info("    [%d] text=%r visible=%s", i, txt[:80], vis)
        except Exception:
            pass

    # ── Helper: is this button an actual time slot (not "Notify me")? ─
    async def _is_real_time_slot(btn) -> bool:
        """Return True if button is a bookable time slot, not a notify button."""
        try:
            text = (await btn.inner_text()).strip().lower()
            # Reject notify / alert buttons
            if any(kw in text for kw in ("notify", "alert", "waitlist")):
                return False
            # Accept if text contains a time pattern (e.g. "6:30 PM")
            if re.search(r"\d{1,2}:\d{2}\s*[ap]m", text, re.IGNORECASE):
                return True
            # Accept if text contains "reserve" or "select table type"
            if "reserve table" in text or "select table type" in text:
                return True
            return False
        except Exception:
            return False

    async def _matches_expected_restaurant(btn) -> bool:
        """Return True if the element appears to belong to the expected restaurant."""
        if not strict_restaurant_filter:
            return True
        try:
            aria = (await btn.get_attribute("aria-label")) or ""
            if not aria:
                return False
            return _normalize_for_match(restaurant_name) in _normalize_for_match(aria)
        except Exception:
            return False

    # ── Try each preferred time in order ──────────────────────────────
    for idx, time_slot in enumerate(time_preferences, 1):
        time_12h = _to_12h(time_slot)
        logger.info(
            "  [%d/%d] Looking for %s (%s)",
            idx, len(time_preferences), time_slot, time_12h,
        )

        # OpenTable renders time slots as <a role="button"> with aria-label
        # like: "Select table type for reservation at ... at 6:30 PM on ..."
        # The visible text is just "6:30 PM".
        #
        # Strategy priority (a[role=button] first, <button> as fallback):
        # 1. <a> inside slot list with matching aria-label time
        # 2. <a> inside slot list with matching text
        # 3. <a> anywhere with "Select table type" + time in aria-label
        # 4. <a> anywhere with "Reserve table" + time in aria-label
        # 5. Listitem containing the time → child <a>
        # 6. <button> fallbacks (in case OT ever changes back)
        strategies: list[tuple[str, "Locator"]] = [
            (
                "slot-list-a-arialabel",
                page.locator(
                    f'[aria-label="Available time slots"] a[aria-label*="at {time_12h}"]'
                ),
            ),
            (
                "slot-list-a-text",
                page.locator(
                    f'[aria-label="Available time slots"] a[role="button"]:has-text("{time_12h}")'
                ),
            ),
            (
                "a-select-table-type",
                page.locator(
                    f'a[aria-label*="Select table type"][aria-label*="at {time_12h}"]'
                ),
            ),
            (
                "a-reserve-table",
                page.locator(
                    f'a[aria-label*="Reserve table"][aria-label*="at {time_12h}"]'
                ),
            ),
            (
                "listitem>a",
                page.locator(
                    f'li:has-text("{time_12h}") >> a[role="button"]'
                ),
            ),
            (
                "slot-list-button",
                page.locator(
                    f'[aria-label="Available time slots"] button:has-text("{time_12h}")'
                ),
            ),
            (
                "data-testid",
                page.locator(
                    f'button[data-testid="time-slot"]:has-text("{time_12h}")'
                ),
            ),
        ]

        for label, loc in strategies:
            try:
                count = await loc.count()
                if count > 0:
                    for i in range(min(count, 5)):
                        el = loc.nth(i)
                        if (
                            await el.is_visible()
                            and await _is_real_time_slot(el)
                            and await _matches_expected_restaurant(el)
                        ):
                            text = ""
                            try:
                                text = (await el.inner_text()).strip()
                            except Exception:
                                pass
                            logger.info(
                                "  ✓ Found via %s [match %d/%d]: "
                                "text=%r — clicking",
                                label, i + 1, count, text[:80],
                            )
                            await el.click()
                            return time_slot
                    logger.debug(
                        "  %s matched %d element(s) but none visible/valid",
                        label, count,
                    )
            except Exception as e:
                logger.debug("  Strategy %s failed: %s", label, e)
                continue

        logger.info("  ✗ Time slot %s not found or not visible", time_12h)

    # ── Fallback: click ANY visible, real time slot element ──────────
    logger.warning(
        "No preferred time slot found — trying any available slot"
    )

    # Primary fallback: <a role="button"> elements in the slot list
    all_slots = page.locator(
        '[aria-label="Available time slots"] a[role="button"]'
    )
    fb_count = await all_slots.count()
    if fb_count > 0:
        logger.info("Found %d <a> slot element(s) — checking for real time slots", fb_count)
        for i in range(fb_count):
            el = all_slots.nth(i)
            if (
                await el.is_visible()
                and await _is_real_time_slot(el)
                and await _matches_expected_restaurant(el)
            ):
                text = (await el.inner_text()).strip()
                logger.info("Clicking fallback slot [%d]: %s", i, text)
                await el.click()
                return _parse_slot_text_to_24h(text)
        logger.info(
            "All %d <a> elements in slot list are non-bookable (notify/alert)",
            fb_count,
        )

    # Secondary fallback: <a> elements with reservation aria-labels
    link_fallback = page.locator(
        'a[aria-label*="Select table type for reservation at"], '
        'a[aria-label*="Reserve table at"]'
    )
    lf_count = await link_fallback.count()
    if lf_count > 0:
        logger.info("Found %d aria-label reservation link(s)", lf_count)
        for i in range(lf_count):
            el = link_fallback.nth(i)
            if (
                await el.is_visible()
                and await _is_real_time_slot(el)
                and await _matches_expected_restaurant(el)
            ):
                text = (await el.inner_text()).strip()
                aria = (await el.get_attribute("aria-label")) or ""
                logger.info(
                    "Clicking link-fallback slot [%d]: text=%r aria=%r",
                    i,
                    text[:80],
                    aria[:120],
                )
                await el.click()
                return _parse_slot_text_to_24h(aria or text)

    # Tertiary fallback: <button> in slot list (in case OT ever changes)
    btn_fallback = page.locator('[aria-label="Available time slots"] button')
    bf_count = await btn_fallback.count()
    if bf_count > 0:
        for i in range(bf_count):
            btn = btn_fallback.nth(i)
            if (
                await btn.is_visible()
                and await _is_real_time_slot(btn)
                and await _matches_expected_restaurant(btn)
            ):
                text = (await btn.inner_text()).strip()
                logger.info("Clicking button-fallback slot [%d]: %s", i, text)
                await btn.click()
                return _parse_slot_text_to_24h(text)

    logger.warning("No bookable time slot elements found anywhere on the page")
    return None


def _parse_slot_text_to_24h(text: str) -> str:
    """Best-effort parse of a slot button text like '5:30 PM' to '17:30'.

    Also handles aria-label strings like
    "Reserve table at ... at 5:30 PM on ..."
    by extracting the time portion first.
    """
    text = text.strip()
    # Try direct parse first
    try:
        dt = datetime.strptime(text, "%I:%M %p")
        return dt.strftime("%H:%M")
    except ValueError:
        pass
    # Extract time from longer strings (e.g. aria-label)
    m = re.search(r"(\d{1,2}:\d{2}\s*[AP]M)", text, re.IGNORECASE)
    if m:
        try:
            dt = datetime.strptime(m.group(1).strip(), "%I:%M %p")
            return dt.strftime("%H:%M")
        except ValueError:
            pass
    return text


# ── Seating type selection ────────────────────────────────────────────


async def _handle_seating_selection(
    page: Page,
    seating_preference: str,
    restaurant_name: str,
    target_date: date,
) -> bool:
    """Handle the seating-type selection step if presented.

    After clicking a time slot, some restaurants show a "Select a table
    type" page (e.g. Bar Seating, Communal Seating, Patio).  The buttons
    use ``data-testid="table-type-button"`` in the current OpenTable UI.

    If *seating_preference* is set, we try to click the matching button.
    Otherwise we click the first available option.

    Returns True if a seating selection step was detected and handled.
    """
    # Check for table-type buttons (primary selector from scouting)
    table_type_buttons = page.locator('button[data-testid="table-type-button"]')
    count = await table_type_buttons.count()

    if count == 0:
        # Fallback: look for known headings that indicate this step exists.
        select_table_heading = page.locator(
            'h3:has-text("Select a table type"), h2:has-text("Select a table type")'
        )
        # NOTE: Don't mix selector engines in a comma-separated CSS selector list
        # (e.g. `h2:has-text(...) , text=/regex/`) — Playwright will treat the
        # whole string as a CSS selector and fail to parse. Keep text-engine
        # selectors separate.
        available_seating_heading = page.locator(
            'h3:has-text("Available seating options"), h2:has-text("Available seating options")'
        )
        available_seating_text = page.locator(
            'text=/Available\\s+seating\\s+options/i'
        )

        select_table = await select_table_heading.count()
        available_seating = (await available_seating_heading.count()) + (
            await available_seating_text.count()
        )

        if select_table == 0 and available_seating == 0:
            logger.debug("No seating selection step detected")
            return False

        # Variant A: "Select a table type" UI, where the options are the buttons.
        if select_table > 0:
            # Heading present but no testid buttons — try generic buttons nearby
            table_type_buttons = page.locator(
                'button[aria-label*="Seating"], '
                'button[aria-label*="Patio"], '
                'button[aria-label*="Bar"], '
                'button[aria-label*="Communal"], '
                'button[aria-label*="Dining"]'
            )
            count = await table_type_buttons.count()
            if count == 0:
                logger.warning("Seating selection heading found but no clickable options")
                return False
        else:
            # Variant B: "Available seating options" UI, where each option row has a generic
            # "Select" button and the option label is nearby.
            select_buttons = page.locator('button:has-text("Select")')
            raw_btn_count = await select_buttons.count()
            if raw_btn_count == 0:
                logger.warning("Available seating options detected but no 'Select' buttons found")
                return False

            # Build candidate option texts by grabbing a meaningful chunk of surrounding text
            # near each button (so we can match seating_preference like "Bar Seating").
            candidates: list[tuple[int, str]] = []
            for i in range(raw_btn_count):
                btn = select_buttons.nth(i)
                try:
                    if not await btn.is_visible():
                        continue
                except Exception:
                    continue

                context_text = ""
                try:
                    context_text = await btn.evaluate(
                        """(el) => {
                          // Walk up the DOM to find a reasonably-sized container that
                          // contains the option label text (not just the button).
                          let n = el;
                          for (let depth = 0; depth < 10; depth++) {
                            n = n.parentElement;
                            if (!n) break;
                            const t = (n.innerText || "").trim();
                            if (!t) continue;
                            if (t.toLowerCase() === "select") continue;
                            // Avoid grabbing the whole page; we only need local context.
                            if (t.length < 2500) return t;
                          }
                          return "";
                        }"""
                    )
                except Exception:
                    context_text = ""

                label = (context_text or (await btn.inner_text()).strip()).strip()
                candidates.append((i, label))

            if not candidates:
                logger.warning("Available seating options detected but no visible 'Select' buttons found")
                return False

            option_texts = [t for _, t in candidates]
            logger.info("Seating options available (%d): %s", len(candidates), option_texts)

            chosen_idx: int | None = None
            if seating_preference:
                pref_lower = seating_preference.lower()
                matches: list[tuple[int, int, str]] = []
                for i, text in candidates:
                    if pref_lower in text.lower():
                        # Prefer the most specific (shortest) context match.
                        matches.append((len(text), i, text))
                if matches:
                    matches.sort()
                    _, chosen_idx, chosen_text = matches[0]
                    logger.info(
                        "Selecting preferred seating: %s (matched '%s')",
                        chosen_text,
                        seating_preference,
                    )
                else:
                    logger.warning(
                        "Preferred seating '%s' not found among %s — selecting first option",
                        seating_preference,
                        option_texts,
                    )

            if chosen_idx is None:
                chosen_idx = candidates[0][0]
                logger.info("Selecting seating option (first available): %s", candidates[0][1])

            chosen_btn = select_buttons.nth(chosen_idx)
            try:
                await chosen_btn.scroll_into_view_if_needed()
            except Exception:
                pass
            await chosen_btn.click()
            await page.wait_for_timeout(2000)
            return True

    # Log all available options
    options: list[str] = []
    for i in range(count):
        label = (await table_type_buttons.nth(i).get_attribute("aria-label")) or ""
        text = (await table_type_buttons.nth(i).inner_text()).strip()
        options.append(label or text)
    logger.info("Seating options available (%d): %s", count, options)

    # Try to match the preference
    if seating_preference:
        pref_lower = seating_preference.lower()
        for i in range(count):
            label = (await table_type_buttons.nth(i).get_attribute("aria-label")) or ""
            text = (await table_type_buttons.nth(i).inner_text()).strip()
            if pref_lower in label.lower() or pref_lower in text.lower():
                logger.info(
                    "Selecting preferred seating: %s (matched '%s')",
                    label or text, seating_preference,
                )
                await table_type_buttons.nth(i).click()
                await page.wait_for_timeout(2000)
                return True

        # Preference not found — fall back to first option
        logger.warning(
            "Preferred seating '%s' not found among %s — selecting first option",
            seating_preference, options,
        )

    # No preference or preference not found: click the first option
    first_label = options[0] if options else "(unknown)"
    logger.info("Selecting seating type: %s (first available)", first_label)
    await table_type_buttons.first.click()
    await page.wait_for_timeout(2000)
    return True


# ── Phone number handling ─────────────────────────────────────────────


async def _fill_phone_number(
    page: Page,
    credentials: Optional["OpenTableCredentials"] = None,
) -> bool:
    """Fill in the phone number field if one is present on the page.

    OpenTable sometimes asks for a phone number during the booking flow
    (e.g. on the diner details page before final confirmation).

    Returns True if a phone number field was found and filled.
    """
    phone = credentials.phone_number if credentials else ""
    if not phone:
        logger.debug("No phone number configured — skipping phone fill")
        return False

    # Look for phone-related input fields
    phone_selectors = [
        'input[name*="phone" i]',
        'input[id*="phone" i]',
        'input[type="tel"]',
        'input[placeholder*="phone" i]',
        'input[aria-label*="phone" i]',
        'input[data-test*="phone" i]',
    ]

    for selector in phone_selectors:
        loc = page.locator(selector)
        try:
            if await loc.count() > 0 and await loc.first.is_visible():
                current_val = await loc.first.input_value()
                if current_val.strip():
                    logger.info("Phone field already has value: %s — skipping", current_val)
                    return False
                await loc.first.fill(phone)
                logger.info("Filled phone number field (selector: %s)", selector)
                return True
        except Exception as e:
            logger.debug("Phone selector %s failed: %s", selector, e)
            continue

    return False


# ── Credit card handling ──────────────────────────────────────────────


async def _handle_credit_card_step(
    page: Page,
    restaurant_name: str,
    target_date: date,
    credentials: Optional["OpenTableCredentials"] = None,
) -> bool:
    """Handle the credit card / deposit approval step if present.

    OpenTable may show a credit card selection or deposit approval screen
    for restaurants that require a card hold.  If a saved card is available
    it will be selected.  If a raw credit card form is presented instead,
    the configured CC details from .env are used to fill it out.

    Returns True if a credit card step was detected and handled.
    """
    page_text = (await page.inner_text("body")).lower()

    # Check if there's any credit card / payment language on the page
    cc_keywords = [
        "credit card",
        "card on file",
        "cancellation fee",
        "no-show fee",
        "cancellation policy",
        "deposit",
        "card ending in",
        "payment",
        "penalty",
    ]

    matched_kw = [kw for kw in cc_keywords if kw in page_text]
    if not matched_kw:
        logger.debug("No credit card step detected (checked %d keywords)", len(cc_keywords))
        return False

    logger.info("Credit card / deposit step detected (matched: %s) — handling", matched_kw)
    await _save_debug_screenshot(
        page, "credit_card_step", restaurant_name, target_date
    )

    # ── Strategy 1: Select a saved credit card (radio button) ─────
    saved_card_found = False
    card_radio = page.locator(
        'input[type="radio"][name*="card" i], '
        'input[type="radio"][name*="payment" i], '
        '[data-test*="saved-card"] input[type="radio"], '
        '[data-test*="payment-method"] input[type="radio"]'
    )
    if await card_radio.count() > 0:
        first_card = card_radio.first
        if not await first_card.is_checked():
            await first_card.click()
            logger.info("Selected first saved credit card (radio)")
        else:
            logger.info("First saved credit card is already selected")
        saved_card_found = True
    else:
        # Maybe the card is shown as a clickable div/button
        card_option = page.locator(
            '[data-test*="saved-card"], '
            '[data-test*="payment-method"], '
            '[class*="payment-card"], '
            '[class*="PaymentCard"], '
            'div:has-text("card ending in") >> nth=0'
        )
        if await card_option.count() > 0:
            await card_option.first.click()
            logger.info("Clicked saved card option")
            saved_card_found = True

    # ── Strategy 1b: Fill raw credit card form if no saved card ───
    if not saved_card_found:
        cc_filled = await _fill_credit_card_form(page, credentials, restaurant_name, target_date)
        if cc_filled:
            logger.info("Filled raw credit card form from configured credentials")

    # ── Strategy 2: Accept cancellation / no-show policy ──────────
    # Look for checkboxes related to policies
    checked_policies = 0

    # Prefer clicking the *label* (inputs are often visually hidden / custom-styled)
    policy_label_selectors = [
        'label:has-text("terms and conditions")',
        'label:has-text("I agree")',
        'label:has-text("I accept")',
        'label:has-text("I understand")',
        'label:has-text("cancellation")',
        'label:has-text("no-show")',
    ]
    for sel in policy_label_selectors:
        labels = page.locator(sel)
        try:
            label_count = await labels.count()
        except Exception as e:
            logger.debug("Policy label selector %s failed to count: %s", sel, e)
            continue

        for i in range(label_count):
            label = labels.nth(i)
            try:
                if not await label.is_visible():
                    continue
                cb = label.locator('input[type="checkbox"]')
                if await cb.count() == 0:
                    continue
                if await cb.first.is_checked():
                    continue
                try:
                    await label.scroll_into_view_if_needed()
                except Exception:
                    pass
                await label.click(timeout=3_000)
                checked_policies += 1
                logger.info(
                    "Checked policy checkbox via label: %s (instance %d)",
                    sel,
                    i + 1,
                )
            except Exception as e:
                logger.debug("Policy label checkbox %s[%d] failed: %s", sel, i, e)

    # Fallback: try matching checkbox inputs directly, then click an associated label/wrapper.
    policy_checkbox = page.locator(
        'input[type="checkbox"][name*="agree" i], '
        'input[type="checkbox"][name*="accept" i], '
        'input[type="checkbox"][name*="policy" i], '
        'input[type="checkbox"][name*="terms" i], '
        'input[type="checkbox"][id*="agree" i], '
        'input[type="checkbox"][id*="policy" i]'
    )
    try:
        policy_count = await policy_checkbox.count()
    except Exception:
        policy_count = 0

    for i in range(policy_count):
        cb = policy_checkbox.nth(i)
        try:
            if await cb.is_checked():
                continue

            try:
                await cb.scroll_into_view_if_needed()
            except Exception:
                pass

            if await cb.is_visible():
                await cb.click(timeout=3_000)
                checked_policies += 1
                logger.info("Checked policy agreement checkbox %d (direct)", i + 1)
                continue

            cb_id = (await cb.get_attribute("id")) or ""
            if cb_id:
                label_for = page.locator(f'label[for="{cb_id}"]')
                if await label_for.count() > 0 and await label_for.first.is_visible():
                    await label_for.first.click(timeout=3_000)
                    checked_policies += 1
                    logger.info("Checked policy agreement checkbox %d (label[for])", i + 1)
                    continue

            ancestor_label = cb.locator("xpath=ancestor::label[1]")
            if await ancestor_label.count() > 0 and await ancestor_label.first.is_visible():
                await ancestor_label.first.click(timeout=3_000)
                checked_policies += 1
                logger.info("Checked policy agreement checkbox %d (ancestor label)", i + 1)
                continue

            # Last resort: force click the hidden input.
            await cb.click(force=True, timeout=3_000)
            checked_policies += 1
            logger.info("Checked policy agreement checkbox %d (force)", i + 1)
        except Exception as e:
            # Never crash a booking attempt for a checkbox click — log and continue.
            logger.warning("Failed to check policy agreement checkbox %d: %s", i + 1, e)

    if checked_policies:
        await page.wait_for_timeout(500)

    # ── Strategy 3: Click any "Continue" or "Agree" button in the
    #    credit card section (NOT the final "Complete" button) ──────
    # IMPORTANT: Scope to main content / forms to avoid clicking FAQ
    # accordion buttons or cookie banners that also contain "Agree".
    cc_continue_selectors = [
        'form button:has-text("Save & continue")',
        'form button:has-text("Save and continue")',
        'main button:has-text("Save & continue")',
        'main button:has-text("Save and continue")',
        '[role="main"] button:has-text("Save & continue")',
        # Only match standalone "Agree" / "I Agree" within forms
        'form button:has-text("I Agree")',
        'form button:has-text("Agree")',
    ]
    cc_continue_clicked = False
    for cc_sel in cc_continue_selectors:
        cc_loc = page.locator(cc_sel)
        try:
            if await cc_loc.count() > 0 and await cc_loc.first.is_visible():
                await cc_loc.first.click()
                logger.info("Clicked credit card continue/agree button (%s)", cc_sel)
                await page.wait_for_timeout(2000)
                cc_continue_clicked = True
                break
        except Exception as e:
            logger.debug("CC continue selector %s failed: %s", cc_sel, e)

    if not cc_continue_clicked:
        logger.debug("No CC continue/agree button found (or all out of scope)")

    await page.wait_for_timeout(500)

    await _save_debug_screenshot(
        page, "credit_card_handled", restaurant_name, target_date
    )

    return True


# ── Raw credit card form filling ─────────────────────────────────────


async def _fill_credit_card_form(
    page: Page,
    credentials: Optional["OpenTableCredentials"],
    restaurant_name: str,
    target_date: date,
) -> bool:
    """Fill out a raw credit card form when no saved card is available.

    OpenTable occasionally presents a full CC entry form instead of using
    a card on file.  The form has a mix of regular ``<input>`` fields
    (name, expiration, ZIP) and **iframe-embedded** fields (card number,
    CVC) that are inside third-party payment iframes for PCI compliance.

    This function handles both field types using Playwright's
    ``frame_locator`` for iframe access.

    Returns True if the form was found and filled.
    """
    if not credentials or not credentials.cc_number:
        logger.warning(
            "Raw CC form detected but no CC_NUMBER configured in .env — cannot fill"
        )
        await _save_debug_screenshot(page, "cc_form_no_creds", restaurant_name, target_date)
        return False

    filled_any = False

    # ── Discover iframes for debugging ────────────────────────────
    iframes = page.locator("iframe")
    iframe_count = await iframes.count()
    logger.info("Found %d iframe(s) on the page", iframe_count)
    iframe_details: list[dict] = []
    for i in range(iframe_count):
        f = iframes.nth(i)
        src = (await f.get_attribute("src")) or ""
        name = (await f.get_attribute("name")) or ""
        title = (await f.get_attribute("title")) or ""
        fid = (await f.get_attribute("id")) or ""
        logger.info(
            "  iframe[%d]: id=%r name=%r title=%r src=%s",
            i, fid, name, title, src[:120],
        )
        iframe_details.append({"index": i, "id": fid, "name": name, "title": title, "src": src})

    # ── Cardholder name (regular input) ───────────────────────────
    if credentials.cc_name:
        name_selectors = [
            'input[aria-label*="Name on card" i]',
            'input[name*="cardholderName" i]',
            'input[name*="cardholder" i]',
            'input[autocomplete="cc-name"]',
            'input[placeholder*="name on card" i]',
            'input[placeholder*="cardholder" i]',
            'input[aria-label*="cardholder" i]',
            'input[data-test*="cardholder" i]',
        ]
        for sel in name_selectors:
            loc = page.locator(sel)
            try:
                if await loc.count() > 0 and await loc.first.is_visible():
                    await loc.first.fill(credentials.cc_name)
                    logger.info("Filled cardholder name (selector: %s)", sel)
                    filled_any = True
                    break
            except Exception as e:
                logger.debug("CC name selector %s failed: %s", sel, e)

    # ── Card number (likely in an iframe) ─────────────────────────
    card_filled = False
    # Strategy A: direct input on page (some forms have it inline)
    cc_num_selectors = [
        'input[name*="cardNumber" i]',
        'input[name*="card_number" i]',
        'input[id*="cardNumber" i]',
        'input[autocomplete="cc-number"]',
        'input[placeholder*="card number" i]',
        'input[aria-label*="card number" i]',
    ]
    for sel in cc_num_selectors:
        loc = page.locator(sel)
        try:
            if await loc.count() > 0 and await loc.first.is_visible():
                await loc.first.fill(credentials.cc_number)
                logger.info("Filled card number (direct input, selector: %s)", sel)
                filled_any = True
                card_filled = True
                break
        except Exception as e:
            logger.debug("CC number selector %s failed: %s", sel, e)

    # Strategy B: card number inside an iframe
    if not card_filled:
        card_iframe_selectors = [
            'iframe[title*="card number" i]',
            'iframe[title*="credit" i]',
            'iframe[name*="card" i]',
            'iframe[name*="credit" i]',
            'iframe[id*="card" i]',
            'iframe[src*="spreedly"]',
            'iframe[src*="stripe"]',
            'iframe[src*="adyen"]',
            'iframe[src*="braintree"]',
            'iframe[src*="payment"]',
        ]
        for iframe_sel in card_iframe_selectors:
            try:
                fl = page.frame_locator(iframe_sel)
                # Try common card number input selectors inside the iframe
                for input_sel in [
                    'input[name="cardnumber"]',
                    'input[name="cardNumber"]',
                    'input[name="card-number"]',
                    'input[autocomplete="cc-number"]',
                    'input[placeholder*="card number" i]',
                    'input[aria-label*="card number" i]',
                    'input[id*="card-number"]',
                    'input[type="tel"]',  # Stripe uses tel inputs
                    "input",  # last resort: any input in the iframe
                ]:
                    loc = fl.locator(input_sel)
                    if await loc.count() > 0:
                        await loc.first.fill(credentials.cc_number)
                        logger.info(
                            "Filled card number via iframe (iframe=%s, input=%s)",
                            iframe_sel, input_sel,
                        )
                        filled_any = True
                        card_filled = True
                        break
                if card_filled:
                    break
            except Exception as e:
                logger.debug("Card iframe %s failed: %s", iframe_sel, e)

        # Strategy C: try ALL iframes if no known selector matched
        if not card_filled and iframe_count > 0:
            logger.info("Trying all %d iframe(s) for card number input", iframe_count)
            for i in range(iframe_count):
                try:
                    fl = page.frame_locator(f"iframe >> nth={i}")
                    for input_sel in [
                        'input[name*="card" i]',
                        'input[autocomplete="cc-number"]',
                        'input[placeholder*="card" i]',
                        'input[type="tel"]',
                    ]:
                        loc = fl.locator(input_sel)
                        if await loc.count() > 0:
                            await loc.first.fill(credentials.cc_number)
                            logger.info(
                                "Filled card number in iframe[%d] (input=%s, "
                                "iframe src=%s)",
                                i, input_sel, iframe_details[i]["src"][:80],
                            )
                            filled_any = True
                            card_filled = True
                            break
                    if card_filled:
                        break
                except Exception as e:
                    logger.debug("iframe[%d] card fill failed: %s", i, e)

    if not card_filled:
        logger.warning("Could not find card number field (direct or iframe)")

    # ── Expiration date (regular input — combined MM/YY field) ────
    exp_filled = False
    if credentials.cc_exp_month and credentials.cc_exp_year:
        exp_year_short = credentials.cc_exp_year[-2:]

        # OpenTable uses a combined "Credit or debit card expiration date"
        # input field with aria-label
        combined_exp_selectors = [
            'input[aria-label*="expiration" i]',
            'input[name*="expir" i]',
            'input[id*="expir" i]',
            'input[autocomplete="cc-exp"]',
            'input[placeholder*="MM" i]',
        ]
        for sel in combined_exp_selectors:
            loc = page.locator(sel)
            try:
                if await loc.count() > 0 and await loc.first.is_visible():
                    exp_val = f"{credentials.cc_exp_month}/{exp_year_short}"
                    await loc.first.fill(exp_val)
                    logger.info("Filled combined expiration: %s (selector: %s)", exp_val, sel)
                    filled_any = True
                    exp_filled = True
                    break
            except Exception as e:
                logger.debug("Exp selector %s failed: %s", sel, e)

        # Fallback: separate month/year selects
        if not exp_filled:
            for sel in ['select[name*="month" i]', 'select[id*="month" i]', 'select[autocomplete="cc-exp-month"]']:
                loc = page.locator(sel)
                try:
                    if await loc.count() > 0 and await loc.first.is_visible():
                        await loc.first.select_option(value=credentials.cc_exp_month)
                        logger.info("Selected exp month (selector: %s)", sel)
                        filled_any = True
                        break
                except Exception as e:
                    logger.debug("Exp month %s failed: %s", sel, e)
            for sel in ['select[name*="year" i]', 'select[id*="year" i]', 'select[autocomplete="cc-exp-year"]']:
                loc = page.locator(sel)
                try:
                    if await loc.count() > 0 and await loc.first.is_visible():
                        await loc.first.select_option(value=credentials.cc_exp_year)
                        logger.info("Selected exp year (selector: %s)", sel)
                        filled_any = True
                        break
                except Exception as e:
                    logger.debug("Exp year %s failed: %s", sel, e)

    # ── CVV / CVC (likely in an iframe) ───────────────────────────
    cvv_filled = False
    if credentials.cc_cvv:
        # Strategy A: direct input on page
        cvv_selectors = [
            'input[name*="cvv" i]',
            'input[name*="cvc" i]',
            'input[name*="securityCode" i]',
            'input[autocomplete="cc-csc"]',
            'input[placeholder*="CVV" i]',
            'input[placeholder*="CVC" i]',
            'input[aria-label*="security code" i]',
            'input[aria-label*="CVV" i]',
            'input[aria-label*="CVC" i]',
        ]
        for sel in cvv_selectors:
            loc = page.locator(sel)
            try:
                if await loc.count() > 0 and await loc.first.is_visible():
                    await loc.first.fill(credentials.cc_cvv)
                    logger.info("Filled CVV/CVC (direct input, selector: %s)", sel)
                    filled_any = True
                    cvv_filled = True
                    break
            except Exception as e:
                logger.debug("CVV selector %s failed: %s", sel, e)

        # Strategy B: CVV inside an iframe
        if not cvv_filled:
            cvv_iframe_selectors = [
                'iframe[title*="cvc" i]',
                'iframe[title*="cvv" i]',
                'iframe[title*="security" i]',
                'iframe[name*="cvc" i]',
                'iframe[name*="cvv" i]',
                'iframe[name*="security" i]',
                'iframe[id*="cvc" i]',
                'iframe[id*="cvv" i]',
            ]
            for iframe_sel in cvv_iframe_selectors:
                try:
                    fl = page.frame_locator(iframe_sel)
                    for input_sel in [
                        'input[name="cvc"]',
                        'input[name="cvv"]',
                        'input[name*="security" i]',
                        'input[autocomplete="cc-csc"]',
                        'input[placeholder*="CVC" i]',
                        'input[placeholder*="CVV" i]',
                        'input[type="tel"]',
                        "input",
                    ]:
                        loc = fl.locator(input_sel)
                        if await loc.count() > 0:
                            await loc.first.fill(credentials.cc_cvv)
                            logger.info(
                                "Filled CVV via iframe (iframe=%s, input=%s)",
                                iframe_sel, input_sel,
                            )
                            filled_any = True
                            cvv_filled = True
                            break
                    if cvv_filled:
                        break
                except Exception as e:
                    logger.debug("CVV iframe %s failed: %s", iframe_sel, e)

            # Strategy C: try ALL iframes (skip ones already used for card)
            if not cvv_filled and iframe_count > 0:
                logger.info("Trying all %d iframe(s) for CVV input", iframe_count)
                for i in range(iframe_count):
                    try:
                        fl = page.frame_locator(f"iframe >> nth={i}")
                        for input_sel in [
                            'input[name*="cvc" i]',
                            'input[name*="cvv" i]',
                            'input[autocomplete="cc-csc"]',
                            'input[placeholder*="CVC" i]',
                            'input[type="tel"]',
                        ]:
                            loc = fl.locator(input_sel)
                            if await loc.count() > 0:
                                await loc.first.fill(credentials.cc_cvv)
                                logger.info(
                                    "Filled CVV in iframe[%d] (input=%s)",
                                    i, input_sel,
                                )
                                filled_any = True
                                cvv_filled = True
                                break
                        if cvv_filled:
                            break
                    except Exception as e:
                        logger.debug("iframe[%d] CVV fill failed: %s", i, e)

    if not cvv_filled and credentials.cc_cvv:
        logger.warning("Could not find CVV/CVC field (direct or iframe)")

    # ── Billing ZIP code (regular input) ──────────────────────────
    if credentials.cc_zip:
        zip_selectors = [
            'input[aria-label*="Zip" i]',
            'input[aria-label*="ZIP" i]',
            'input[aria-label*="postal" i]',
            'input[name*="zip" i]',
            'input[name*="postal" i]',
            'input[name*="billingZip" i]',
            'input[autocomplete="billing postal-code"]',
            'input[autocomplete="postal-code"]',
            'input[placeholder*="ZIP" i]',
            'input[placeholder*="postal" i]',
            'input[data-test*="zip" i]',
        ]
        for sel in zip_selectors:
            loc = page.locator(sel)
            try:
                if await loc.count() > 0 and await loc.first.is_visible():
                    await loc.first.fill(credentials.cc_zip)
                    logger.info("Filled billing ZIP (selector: %s)", sel)
                    filled_any = True
                    break
            except Exception as e:
                logger.debug("ZIP selector %s failed: %s", sel, e)

    if filled_any:
        logger.info(
            "CC form fill summary: card=%s, exp=%s, cvv=%s, name=%s, zip=%s",
            "✓" if card_filled else "✗",
            "✓" if exp_filled else "✗",
            "✓" if cvv_filled else "✗",
            "✓" if credentials.cc_name else "n/a",
            "✓" if credentials.cc_zip else "n/a",
        )
        await _save_debug_screenshot(page, "cc_form_filled", restaurant_name, target_date)
    else:
        logger.warning("CC form detected but could not fill any fields — taking screenshot for debug")
        await _save_debug_screenshot(page, "cc_form_unfilled", restaurant_name, target_date)

    return filled_any


# ── Pre-completion checkboxes ─────────────────────────────────────────


async def _handle_pre_completion_checkboxes(
    page: Page,
    restaurant_name: str,
    target_date: date,
) -> int:
    """Check all required/optional checkboxes before clicking Complete.

    Handles:
    - "I agree to the restaurant's terms and conditions"
    - "Add this card to your account"
    - Any other policy/agreement checkboxes that weren't caught earlier

    Returns the number of checkboxes checked.
    """
    checked_count = 0

    # ── Terms and conditions checkbox ──────────────────────────────
    terms_selectors = [
        'label:has-text("I agree to the restaurant") input[type="checkbox"]',
        'label:has-text("terms and conditions") input[type="checkbox"]',
        'label:has-text("I agree to") input[type="checkbox"]',
        'label:has-text("I agree") input[type="checkbox"]',
        'label:has-text("I accept") input[type="checkbox"]',
        'label:has-text("I understand") input[type="checkbox"]',
        'input[type="checkbox"][name*="terms" i]',
        'input[type="checkbox"][name*="agree" i]',
        'input[type="checkbox"][id*="terms" i]',
    ]

    for sel in terms_selectors:
        loc = page.locator(sel)
        try:
            count = await loc.count()
            for i in range(count):
                cb = loc.nth(i)
                if await cb.is_checked():
                    continue

                try:
                    await cb.scroll_into_view_if_needed()
                except Exception:
                    pass

                if await cb.is_visible():
                    await cb.click(timeout=3_000)
                    checked_count += 1
                    logger.info(
                        "Checked terms/conditions checkbox: %s (instance %d, direct)",
                        sel, i + 1,
                    )
                    continue

                # Hidden input — try clicking the associated label[for].
                cb_id = (await cb.get_attribute("id")) or ""
                if cb_id:
                    label_for = page.locator(f'label[for="{cb_id}"]')
                    if await label_for.count() > 0 and await label_for.first.is_visible():
                        await label_for.first.click(timeout=3_000)
                        checked_count += 1
                        logger.info(
                            "Checked terms/conditions checkbox: %s (instance %d, label[for])",
                            sel, i + 1,
                        )
                        continue

                # Try clicking the nearest ancestor <label>.
                ancestor_label = cb.locator("xpath=ancestor::label[1]")
                if await ancestor_label.count() > 0 and await ancestor_label.first.is_visible():
                    await ancestor_label.first.click(timeout=3_000)
                    checked_count += 1
                    logger.info(
                        "Checked terms/conditions checkbox: %s (instance %d, ancestor label)",
                        sel, i + 1,
                    )
                    continue

                # Last resort: force-click the hidden input.
                await cb.click(force=True, timeout=3_000)
                checked_count += 1
                logger.info(
                    "Checked terms/conditions checkbox: %s (instance %d, force)",
                    sel, i + 1,
                )
        except Exception as e:
            logger.debug("Terms checkbox selector %s failed: %s", sel, e)

    # ── "Add this card to your account" checkbox ──────────────────
    add_card_selectors = [
        'label:has-text("Add this card to your account") input[type="checkbox"]',
        'label:has-text("Add this card") input[type="checkbox"]',
        'label:has-text("Save this card") input[type="checkbox"]',
        'label:has-text("save card") input[type="checkbox"]',
        'label:has-text("Remember this card") input[type="checkbox"]',
        'input[type="checkbox"][name*="save" i]',
    ]

    for sel in add_card_selectors:
        loc = page.locator(sel)
        try:
            count = await loc.count()
            for i in range(count):
                cb = loc.nth(i)
                if await cb.is_checked():
                    continue

                try:
                    await cb.scroll_into_view_if_needed()
                except Exception:
                    pass

                if await cb.is_visible():
                    await cb.click(timeout=3_000)
                    checked_count += 1
                    logger.info(
                        "Checked add-card-to-account checkbox: %s (instance %d, direct)",
                        sel, i + 1,
                    )
                    continue

                cb_id = (await cb.get_attribute("id")) or ""
                if cb_id:
                    label_for = page.locator(f'label[for="{cb_id}"]')
                    if await label_for.count() > 0 and await label_for.first.is_visible():
                        await label_for.first.click(timeout=3_000)
                        checked_count += 1
                        logger.info(
                            "Checked add-card-to-account checkbox: %s (instance %d, label[for])",
                            sel, i + 1,
                        )
                        continue

                ancestor_label = cb.locator("xpath=ancestor::label[1]")
                if await ancestor_label.count() > 0 and await ancestor_label.first.is_visible():
                    await ancestor_label.first.click(timeout=3_000)
                    checked_count += 1
                    logger.info(
                        "Checked add-card-to-account checkbox: %s (instance %d, ancestor label)",
                        sel, i + 1,
                    )
                    continue

                await cb.click(force=True, timeout=3_000)
                checked_count += 1
                logger.info(
                    "Checked add-card-to-account checkbox: %s (instance %d, force)",
                    sel, i + 1,
                )
        except Exception as e:
            logger.debug("Add card checkbox selector %s failed: %s", sel, e)

    if checked_count > 0:
        await page.wait_for_timeout(500)
        await _save_debug_screenshot(
            page, "checkboxes_checked", restaurant_name, target_date
        )

    return checked_count


# ── Mid-booking verification ─────────────────────────────────────────


async def _handle_mid_booking_verification(
    page: Page,
    credentials: Optional["OpenTableCredentials"] = None,
) -> bool:
    """Handle identity verification that may appear during the booking flow.

    OpenTable may ask to verify the user's identity mid-booking via phone
    or email.  We always prefer **email** verification because the system
    has IMAP access to retrieve the OTP code.

    Returns True if a verification step was detected and handled.
    """
    page_text = (await page.inner_text("body")).lower()

    verification_keywords = [
        "confirm it's you",
        "confirm it\u2019s you",   # curly apostrophe
        "verify your identity",
        "verification code",
        "send a code",
        "we need to verify",
    ]

    if not any(kw in page_text for kw in verification_keywords):
        return False

    logger.info("Mid-booking verification prompt detected — handling via email")

    if not credentials:
        logger.warning("No credentials available for mid-booking verification")
        return False

    # ── Click "Use email instead" if phone is the default ─────────
    email_link = page.locator(
        'button:has-text("Use email instead"), '
        'a:has-text("Use email instead"), '
        'button:has-text("use email"), '
        'a:has-text("use email")'
    )
    if await email_link.count() > 0:
        await email_link.first.click()
        logger.info("Clicked 'Use email instead' for mid-booking verification")
        await page.wait_for_timeout(2000)

    # ── Clear old OTP emails so we only pick up the fresh one ─────
    from ..imap_otp import clear_existing_otp_emails, fetch_otp_from_email

    clear_existing_otp_emails(
        credentials.imap_host,
        credentials.imap_user,
        credentials.imap_password,
    )

    # ── Enter email if an email input is present ──────────────────
    email_input = page.locator(
        'input[type="email"], '
        'input[name="email"], '
        'input[placeholder*="email" i], '
        'input[aria-label*="email" i]'
    )
    if await email_input.count() > 0:
        await email_input.first.fill(credentials.email)
        logger.info("Entered email for mid-booking verification: %s", credentials.email)

        # Submit the email form
        submit_btn = page.locator(
            '[data-test="continue-button"], '
            'button[type="submit"], '
            'button:has-text("Continue"), '
            'button:has-text("Send"), '
            'button:has-text("Next")'
        )
        if await submit_btn.count() > 0:
            await submit_btn.first.click()
            logger.info("Submitted email for verification")
            await page.wait_for_timeout(5000)
    else:
        logger.debug("No email input found — verification may use phone by default")

    # ── Retrieve OTP from inbox via IMAP ──────────────────────────
    otp = fetch_otp_from_email(
        credentials.imap_host,
        credentials.imap_user,
        credentials.imap_password,
    )

    if not otp:
        logger.error("Failed to retrieve OTP for mid-booking verification")
        return False

    logger.info("Retrieved OTP for mid-booking verification: %s", otp)

    # ── Enter and submit the OTP ──────────────────────────────────
    from .auth import _enter_otp, _submit_otp_if_needed

    otp_entered = await _enter_otp(page, otp)
    if otp_entered:
        await _submit_otp_if_needed(page)
        await page.wait_for_timeout(3000)
        logger.info("OTP submitted for mid-booking verification — continuing")
        return True

    logger.warning("Could not enter OTP for mid-booking verification")
    return False


# ── Final confirmation ────────────────────────────────────────────────


async def _click_complete_reservation(
    page: Page,
    restaurant_name: str,
    target_date: date,
) -> bool:
    """Click the final "Complete reservation" button.

    Returns True if a confirmation button was found and clicked.
    """
    # Specific selectors first, then broader ones
    confirm_selectors = [
        'button[data-test*="complete-reservation"]',
        'button[data-test*="complete"]',
        'button:has-text("Complete reservation")',
        'button:has-text("Complete Reservation")',
        'button:has-text("Confirm reservation")',
        'button:has-text("Confirm Reservation")',
        'button:has-text("Book")',
        'button[type="submit"]:has-text("Complete")',
        'button[type="submit"]:has-text("Confirm")',
    ]

    for selector in confirm_selectors:
        loc = page.locator(selector)
        try:
            if await loc.count() > 0 and await loc.first.is_visible():
                logger.info("Clicking confirmation button: %s", selector)
                await loc.first.click()
                return True
        except Exception as e:
            logger.debug("Confirm selector %s failed: %s", selector, e)
            continue

    # Last resort: any visible submit button in the main content
    submit = page.locator(
        'main button[type="submit"], '
        'form button[type="submit"], '
        '[role="main"] button[type="submit"]'
    )
    if await submit.count() > 0:
        logger.info("Clicking fallback submit button")
        await submit.first.click()
        return True

    logger.error("No confirmation button found on page")
    await _save_debug_screenshot(
        page, "no_confirm_button", restaurant_name, target_date
    )
    return False


# ── Confirmation ID extraction ────────────────────────────────────────


async def _extract_confirmation_id(page: Page) -> Optional[str]:
    """Try to extract a confirmation/reservation number from the page."""
    # Look for explicit confirmation number elements
    conf_selectors = [
        '[data-test*="confirmation"]',
        '[data-test*="reservation-number"]',
        '[class*="confirmation"]',
        '[class*="Confirmation"]',
    ]

    for selector in conf_selectors:
        el = page.locator(selector)
        if await el.count() > 0:
            text = (await el.first.inner_text()).strip()
            match = re.search(r"#?\s*(\w{6,})", text)
            if match:
                return match.group(1)
            if text:
                return text

    # Fallback: search the page text for confirmation patterns
    body_text = await page.inner_text("body")
    patterns = [
        r"[Cc]onfirmation\s*#?\s*[:.]?\s*(\w{6,})",
        r"[Rr]eservation\s*#?\s*[:.]?\s*(\w{6,})",
        r"[Bb]ooking\s*#?\s*[:.]?\s*(\w{6,})",
    ]
    for pattern in patterns:
        match = re.search(pattern, body_text)
        if match:
            return match.group(1)

    return None


# ── Page pre-load ─────────────────────────────────────────────────────


async def preload_restaurant_page(page: Page, restaurant_url: str) -> None:
    """Pre-load the restaurant page to reduce latency at booking time.

    Call this before midnight so the page is warm in the browser.
    """
    import time as _time
    _t0 = _time.monotonic()
    logger.info("Pre-loading restaurant page: %s", restaurant_url)
    await navigate_with_retry(page, restaurant_url)
    await page.wait_for_timeout(2000)
    elapsed = _time.monotonic() - _t0
    logger.info("Restaurant page pre-loaded in %.1f s", elapsed)
