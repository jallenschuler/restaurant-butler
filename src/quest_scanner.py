"""Availability scanner for quest mode.

Checks OpenTable restaurant pages for available time slots within a
quest's configured date/time range, and books the first match found.

The scanner iterates through restaurants in preference order, and for
each restaurant tries each active date.  On the first available slot
that falls within the quest's time window, it books immediately.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Optional

from playwright.async_api import Page

from .config import BlackoutConfig, OpenTableCredentials
from .opentable.booking import (
    BookingResult,
    _build_search_url,
    _classify_page_state,
    _click_best_time_slot,
    _fill_phone_number,
    _handle_seating_selection,
    _handle_credit_card_step,
    _click_complete_reservation,
    _validate_booking_target,
    _extract_confirmation_id,
    _save_debug_screenshot,
    _to_12h,
)
from .opentable.browser import navigate_with_retry
from .opentable.reservations import verify_upcoming_reservation
from .quest import Quest, QuestRestaurant

logger = logging.getLogger(__name__)


@dataclass
class QuestScanResult:
    """Result of scanning for quest availability."""

    found: bool
    restaurant_name: Optional[str] = None
    restaurant_url: Optional[str] = None
    booking_date: Optional[date] = None
    booking_time: Optional[str] = None
    party_size: int = 2
    confirmation_id: Optional[str] = None
    error: Optional[str] = None
    screenshot_path: Optional[str] = None
    checks_performed: int = 0


async def scan_and_book_quest(
    page: Page,
    quest: Quest,
    dry_run: bool = False,
    credentials: Optional[OpenTableCredentials] = None,
    blackouts: Optional[BlackoutConfig] = None,
) -> QuestScanResult:
    """Scan for availability across all quest restaurants/dates and book.

    Iterates restaurants in preference order, then dates (soonest first).
    For each combination, loads the OpenTable page and checks for
    available time slots within the quest's time range.

    On the first available slot, attempts to book it immediately.

    Args:
        page: Authenticated Playwright page.
        quest: The quest to fulfill.
        dry_run: If True, stop before final confirmation.

    Returns:
        QuestScanResult with details of what was found/booked.
    """
    import time as _time

    active_dates = quest.active_dates()
    if blackouts is not None:
        active_dates = [d for d in active_dates if not blackouts.is_blackout(d)]
    time_prefs = quest.time_preferences()
    checks = 0

    logger.info("=" * 50)
    logger.info("QUEST SCAN: %s — %r", quest.id, quest.description)
    logger.info("  Restaurants (%d, by preference):", len(quest.restaurants))
    for i, r in enumerate(quest.restaurants, 1):
        logger.info("    %d. %s", i, r.name)
    logger.info("  Active dates: %s", [d.isoformat() for d in active_dates])
    logger.info("  Time range: %s–%s (slots: %s)", quest.time_range_start, quest.time_range_end, time_prefs)
    logger.info("  Party size: %d | Dry run: %s", quest.party_size, dry_run)

    if not active_dates:
        if blackouts is not None:
            logger.warning(
                "Quest %s has no active dates after applying global blackouts",
                quest.id,
            )
            return QuestScanResult(
                found=False,
                error="All active dates are blacked out by config",
                checks_performed=0,
            )

        logger.warning("Quest %s has no active dates remaining", quest.id)
        return QuestScanResult(found=False, error="No active dates remaining", checks_performed=0)

    if not quest.restaurants:
        logger.warning("Quest %s has no restaurants configured", quest.id)
        return QuestScanResult(found=False, error="No restaurants configured", checks_performed=0)

    for rest in quest.restaurants:
        for target_date in active_dates:
            checks += 1
            logger.info(
                "  [Check %d] %s on %s (%s)",
                checks, rest.name, target_date, target_date.strftime("%A"),
            )

            # Use the middle of the time range for the search URL
            # (OpenTable shows ±2.5 hours of slots)
            mid_time = time_prefs[len(time_prefs) // 2] if time_prefs else "19:00"
            search_url = _build_search_url(rest.url, target_date, mid_time, quest.party_size)

            try:
                await navigate_with_retry(page, search_url)
            except Exception as e:
                logger.warning("    Navigation failed for %s: %s", rest.name, e)
                continue

            # Wait for page JS to render time-slot buttons (they load async)
            await page.wait_for_timeout(5000)

            # Classify page state
            state = await _classify_page_state(page)
            logger.info("    Page state: %s", state)

            if state in ("beyond_window", "sold_out"):
                logger.info("    No availability — skipping")
                continue

            # State is "available" — look for slots in our time range
            logger.info("    Availability detected! Scanning for matching time slots…")

            # Try to click a slot within our time preferences
            clicked_time = await _click_best_time_slot(
                page, time_prefs, target_date, rest.name
            )

            if not clicked_time:
                logger.info("    Available slots found but none match our time range — skipping")
                await _save_debug_screenshot(page, "quest_no_match", rest.name, target_date)
                continue

            # We found and clicked a slot!
            logger.info(
                "    ✓ MATCH FOUND: %s at %s on %s — proceeding to book",
                rest.name, clicked_time, target_date,
            )

            # Wait for next page (seating options or booking details)
            await page.wait_for_timeout(4000)
            await _save_debug_screenshot(page, "quest_slot_clicked", rest.name, target_date)

            # Handle seating type selection (e.g. Bar Seating, Patio)
            seating_handled = await _handle_seating_selection(
                page, rest.seating_preference, rest.name, target_date,
            )
            if seating_handled:
                logger.info("    Seating selection handled (pref: %s)", rest.seating_preference or "any")
                await page.wait_for_timeout(3000)
                await _save_debug_screenshot(page, "quest_post_seating", rest.name, target_date)

            # Handle phone number input
            phone_handled = await _fill_phone_number(page, credentials)
            if phone_handled:
                logger.info("    Phone number filled")

            # Handle credit card step
            cc_handled = await _handle_credit_card_step(page, rest.name, target_date, credentials)
            if cc_handled:
                logger.info("    Credit card step handled")

            # Dry run — stop here
            if dry_run:
                logger.info("    DRY RUN — would book %s at %s on %s", rest.name, clicked_time, target_date)
                screenshot = await _save_debug_screenshot(
                    page, "quest_dry_run", rest.name, target_date
                )
                return QuestScanResult(
                    found=True,
                    restaurant_name=rest.name,
                    restaurant_url=rest.url,
                    booking_date=target_date,
                    booking_time=clicked_time,
                    party_size=quest.party_size,
                    error="dry_run",
                    screenshot_path=screenshot,
                    checks_performed=checks,
                )

            # Click "Complete reservation"
            ok, err, screenshot = await _validate_booking_target(
                page,
                expected_restaurant=rest.name,
                expected_date=target_date,
                expected_time_24=clicked_time,
                expected_party_size=quest.party_size,
                debug_restaurant=rest.name,
                debug_date=target_date,
                label="quest_pre_confirm_validate",
            )
            if not ok:
                logger.error("    %s", err)
                return QuestScanResult(
                    found=True,
                    restaurant_name=rest.name,
                    restaurant_url=rest.url,
                    booking_date=target_date,
                    booking_time=clicked_time,
                    party_size=quest.party_size,
                    error=err,
                    screenshot_path=screenshot,
                    checks_performed=checks,
                )

            confirmed = await _click_complete_reservation(page, rest.name, target_date)
            if not confirmed:
                logger.warning("    Could not find confirmation button")
                screenshot = await _save_debug_screenshot(
                    page, "quest_no_confirm_btn", rest.name, target_date
                )
                return QuestScanResult(
                    found=True,
                    restaurant_name=rest.name,
                    restaurant_url=rest.url,
                    booking_date=target_date,
                    booking_time=clicked_time,
                    party_size=quest.party_size,
                    error="Confirmation button not found",
                    screenshot_path=screenshot,
                    checks_performed=checks,
                )

            # Verify success
            await page.wait_for_timeout(5000)
            await _save_debug_screenshot(page, "quest_post_confirm", rest.name, target_date)

            confirmation_id = await _extract_confirmation_id(page)
            page_text = await page.inner_text("body")
            page_lower = page_text.lower()

            success_indicators = [
                "reservation confirmed",
                "you're all set",
                "you\u2019re all set",
                "booking confirmed",
                "reservation is confirmed",
                "see you",
                "confirmed",
                "confirmation",
            ]
            is_confirmed = any(ind in page_lower for ind in success_indicators)

            if is_confirmed:
                logger.info(
                    "Quest confirmation page indicates success — verifying in Upcoming reservations…"
                )
                screenshot = await _save_debug_screenshot(page, "quest_SUCCESS", rest.name, target_date)

                verified = await verify_upcoming_reservation(
                    page,
                    expected_restaurant=rest.name,
                    expected_date=target_date,
                    expected_time_24=clicked_time,
                    expected_party_size=quest.party_size,
                )
                if not verified:
                    screenshot2 = await _save_debug_screenshot(
                        page, "quest_account_verify_failed", rest.name, target_date
                    )
                    return QuestScanResult(
                        found=True,
                        restaurant_name=rest.name,
                        restaurant_url=rest.url,
                        booking_date=target_date,
                        booking_time=clicked_time,
                        party_size=quest.party_size,
                        confirmation_id=None,
                        error=(
                            "Confirmation page looked successful, but reservation was not found "
                            "in Upcoming reservations — refusing to mark quest fulfilled."
                        ),
                        screenshot_path=screenshot2 or screenshot,
                        checks_performed=checks,
                    )

                logger.info(
                    "🎉 QUEST VERIFIED: %s at %s on %s (confirmation: %s)",
                    rest.name, target_date, clicked_time, confirmation_id,
                )
                return QuestScanResult(
                    found=True,
                    restaurant_name=rest.name,
                    restaurant_url=rest.url,
                    booking_date=target_date,
                    booking_time=clicked_time,
                    party_size=quest.party_size,
                    confirmation_id=confirmation_id,
                    screenshot_path=screenshot,
                    checks_performed=checks,
                )

            # Ambiguous outcome
            logger.warning(
                "    Booking outcome unclear — assuming success with caution"
            )
            screenshot = await _save_debug_screenshot(
                page, "quest_uncertain", rest.name, target_date
            )
            verified = await verify_upcoming_reservation(
                page,
                expected_restaurant=rest.name,
                expected_date=target_date,
                expected_time_24=clicked_time,
                expected_party_size=quest.party_size,
            )
            if verified:
                logger.info("Post-booking verify succeeded despite ambiguous confirmation page — treating as fulfilled")
                return QuestScanResult(
                    found=True,
                    restaurant_name=rest.name,
                    restaurant_url=rest.url,
                    booking_date=target_date,
                    booking_time=clicked_time,
                    party_size=quest.party_size,
                    confirmation_id=confirmation_id,
                    screenshot_path=screenshot,
                    checks_performed=checks,
                )

            screenshot2 = await _save_debug_screenshot(
                page, "quest_account_verify_failed", rest.name, target_date
            )
            return QuestScanResult(
                found=True,
                restaurant_name=rest.name,
                restaurant_url=rest.url,
                booking_date=target_date,
                booking_time=clicked_time,
                party_size=quest.party_size,
                confirmation_id=None,
                error=(
                    "Confirmation outcome unclear and reservation not found in Upcoming reservations — "
                    "refusing to mark quest fulfilled."
                ),
                screenshot_path=screenshot2 or screenshot,
                checks_performed=checks,
            )

    # Exhausted all restaurant/date combos — nothing found
    logger.info(
        "Quest %s: no availability found across %d check(s)",
        quest.id, checks,
    )
    return QuestScanResult(
        found=False,
        error="No availability found across all restaurants and dates",
        checks_performed=checks,
    )
