"""Scrape existing reservations from OpenTable account."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Optional

from playwright.async_api import Page

from .browser import navigate_with_retry

logger = logging.getLogger(__name__)

DINING_DASHBOARD_URL = "https://www.opentable.com/user/dining-dashboard"


@dataclass
class OpenTableReservation:
    """A reservation as seen on the OpenTable account page."""

    restaurant_name: str
    booking_date: date
    booking_time: str  # HH:MM (24h)
    party_size: int
    status: str  # upcoming, completed, cancelled
    confirmation_id: Optional[str] = None


async def fetch_upcoming_reservations(page: Page) -> list[OpenTableReservation]:
    """Navigate to the dining dashboard and scrape upcoming reservations.

    Returns a list of upcoming (confirmed) reservations found in the account.
    """
    logger.info("Fetching upcoming reservations from OpenTable account")
    logger.info("  Navigating to: %s", DINING_DASHBOARD_URL)
    await navigate_with_retry(page, DINING_DASHBOARD_URL)

    # Wait for the page to fully render
    try:
        await page.wait_for_selector("main, [role='main']", timeout=15_000)
        logger.debug("  Main content element found")
    except Exception:
        logger.warning("  Dashboard took long to load — proceeding with scrape anyway")

    await page.wait_for_timeout(3000)

    # Get the full page text — the dining dashboard renders a clean
    # text structure that is very reliable to parse.
    main = page.locator("main, [role='main']").first
    all_text = await main.inner_text()
    text_len = len(all_text)
    logger.info("  Dashboard text retrieved: %d chars", text_len)
    logger.debug("  Dashboard text (first 2000 chars): %s", all_text[:2000])

    reservations = _parse_upcoming_from_text(all_text)
    logger.info("Scraped %d upcoming reservation(s) from OpenTable", len(reservations))
    for r in reservations:
        logger.info(
            "  • %s — %s at %s (%d guests, %s)",
            r.restaurant_name, r.booking_date, r.booking_time,
            r.party_size, r.status,
        )
    return reservations


# ── Post-booking verification ─────────────────────────────────────────


def _normalize_for_match(s: str) -> str:
    s = s.lower().strip()
    s = s.replace("&", "and")
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _names_match(expected: str, actual: str) -> bool:
    e = _normalize_for_match(expected)
    a = _normalize_for_match(actual)
    return bool(e) and bool(a) and (e in a or a in e)


def _reservation_matches(
    expected_restaurant: str,
    expected_date: date,
    expected_time_24: str,
    expected_party_size: int,
    r: OpenTableReservation,
) -> bool:
    if not _names_match(expected_restaurant, r.restaurant_name):
        return False
    if r.booking_date != expected_date:
        return False
    if r.booking_time != expected_time_24:
        return False
    if r.party_size != expected_party_size:
        return False
    if r.status != "upcoming":
        return False
    return True


async def verify_upcoming_reservation(
    page: Page,
    *,
    expected_restaurant: str,
    expected_date: date,
    expected_time_24: str,
    expected_party_size: int,
    retries: int = 4,
    delay_seconds: float = 3.0,
) -> Optional[OpenTableReservation]:
    """Verify a reservation exists in the OpenTable account's Upcoming list.

    This is a safety net: we only treat a booking as successful if it shows up
    on the dining dashboard. OpenTable can sometimes render multiple restaurants'
    slot widgets on one page; this prevents false "success" reports.
    """
    attempts = max(1, retries)
    for attempt in range(1, attempts + 1):
        logger.info(
            "Post-booking verify [%d/%d]: looking for %s on %s at %s (party=%d) in Upcoming",
            attempt,
            attempts,
            expected_restaurant,
            expected_date,
            expected_time_24,
            expected_party_size,
        )
        try:
            upcoming = await fetch_upcoming_reservations(page)
        except Exception as e:
            logger.warning("Post-booking verify: failed to fetch upcoming reservations: %s", e)
            upcoming = []

        for r in upcoming:
            if _reservation_matches(
                expected_restaurant,
                expected_date,
                expected_time_24,
                expected_party_size,
                r,
            ):
                logger.info(
                    "Post-booking verify: ✅ found reservation in account: %s on %s at %s (party=%d)",
                    r.restaurant_name,
                    r.booking_date,
                    r.booking_time,
                    r.party_size,
                )
                return r

        logger.info("Post-booking verify: not found yet")
        if attempt < attempts:
            await page.wait_for_timeout(int(delay_seconds * 1000))

    logger.error(
        "Post-booking verify: ❌ reservation not found in Upcoming after %d attempt(s)",
        attempts,
    )
    return None


# ── Text-based parser ────────────────────────────────────────────────


def _parse_upcoming_from_text(text: str) -> list[OpenTableReservation]:
    """Parse the upcoming reservations section from the dashboard text.

    The dining dashboard text has this structure::

        Upcoming reservations
        <Restaurant Name>
        Reservation confirmed
        <party_size>
        <Day>, <Month> <DayNum> at <Time> <AM/PM>
        Past reservations
        ...

    We extract everything between "Upcoming reservations" and
    "Past reservations" and parse each reservation block.
    """
    # Isolate the upcoming section
    upcoming_match = re.search(
        r"Upcoming\s+reservations\s*\n(.*?)(?:Past\s+reservations|$)",
        text,
        re.DOTALL | re.IGNORECASE,
    )

    if not upcoming_match:
        logger.info("Parser: no 'Upcoming reservations' section found in page text")
        return []

    upcoming_text = upcoming_match.group(1).strip()
    if not upcoming_text:
        logger.info("Parser: 'Upcoming reservations' section is empty")
        return []

    lines = upcoming_text.splitlines()
    logger.info("Parser: found 'Upcoming reservations' section (%d lines)", len(lines))
    logger.debug("Upcoming section text:\n%s", upcoming_text)

    # Split into individual reservation blocks.
    # Each block starts with a restaurant name and contains a date line
    # like "Thu, Mar 19 at 5:30 PM".
    #
    # Strategy: find every date-like line, then look backwards for the
    # restaurant name and party size.
    date_pattern = re.compile(
        r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)\w*,?\s+"
        r"(\w+)\s+(\d{1,2})\s+at\s+"
        r"(\d{1,2}):(\d{2})\s*(AM|PM)",
        re.IGNORECASE,
    )

    reservations: list[OpenTableReservation] = []

    for i, line in enumerate(lines):
        m = date_pattern.search(line.strip())
        if not m:
            continue

        month_str, day_str, hour_str, minute_str, ampm = m.groups()

        # ── Parse date (no year — infer from context) ────────────
        booking_date = _parse_date_no_year(month_str, int(day_str))
        if not booking_date:
            logger.debug("Could not parse date from line: %s", line.strip())
            continue

        # ── Parse time ───────────────────────────────────────────
        hour = int(hour_str)
        minute = int(minute_str)
        if ampm.upper() == "PM" and hour != 12:
            hour += 12
        elif ampm.upper() == "AM" and hour == 12:
            hour = 0
        booking_time = f"{hour:02d}:{minute:02d}"

        # ── Look backwards for party size and restaurant name ────
        party_size = 2  # default
        restaurant_name = ""

        # Walk backwards through the preceding lines
        for j in range(i - 1, max(i - 6, -1), -1):
            prev = lines[j].strip()
            if not prev:
                continue

            # Party size is typically a standalone number
            if re.fullmatch(r"\d{1,2}", prev) and not restaurant_name:
                party_size = int(prev)
                continue

            # Skip status lines
            if re.match(
                r"(Reservation\s+(confirmed|completed|cancelled|canceled))",
                prev,
                re.IGNORECASE,
            ):
                continue

            # The first non-status, non-number line going up is the restaurant name
            if not restaurant_name:
                restaurant_name = prev
                break

        if not restaurant_name:
            logger.debug("Could not determine restaurant name for date line: %s", line.strip())
            continue

        res = OpenTableReservation(
            restaurant_name=restaurant_name,
            booking_date=booking_date,
            booking_time=booking_time,
            party_size=party_size,
            status="upcoming",
        )
        reservations.append(res)
        logger.debug(
            "Parsed reservation: %s on %s at %s (%d guests)",
            res.restaurant_name,
            res.booking_date,
            res.booking_time,
            res.party_size,
        )

    return reservations


def _parse_date_no_year(month_str: str, day: int) -> Optional[date]:
    """Parse a month name + day into a date, inferring the year.

    If the date would be in the past (more than 30 days ago), assume
    it's next year.  Otherwise use the current year.
    """
    today = date.today()

    # Parse month name (abbreviated or full)
    for fmt in ("%B", "%b"):
        try:
            month = datetime.strptime(month_str, fmt).month
            break
        except ValueError:
            continue
    else:
        return None

    # Try current year first
    try:
        candidate = date(today.year, month, day)
    except ValueError:
        return None

    # If more than 30 days in the past, it's probably next year
    if (today - candidate).days > 30:
        try:
            candidate = date(today.year + 1, month, day)
        except ValueError:
            return None

    return candidate
