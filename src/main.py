"""Main entry point and orchestration for the restaurant butler.

Default mode is **daemon** — the process runs indefinitely, sleeping between
jobs and waking at the right moment to attempt bookings.  One-shot modes
(``--check``, ``--once``) are available for debugging and manual runs.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

from .config import AppConfig, RestaurantConfig, load_config
from .notifications import EmailNotifier
from .opentable import auth, booking, reservations
from .opentable.browser import BrowserManager
from .opentable.reservations import OpenTableReservation
from .quest import Quest, discover_quests, move_quest_file
from .quest_scanner import QuestScanResult, scan_and_book_quest
from .scheduler import (
    ScheduledJob,
    now_cst,
    plan_jobs,
    plan_quest_polls,
    precision_wait_until_midnight,
    sleep_until,
    compute_target_date,
    compute_next_midnight,
)
from .state import StateDB
from .maintenance import run_garbage_collection

logger = logging.getLogger("restaurant_butler")

# ── Graceful shutdown ─────────────────────────────────────────────────

_shutdown_event = asyncio.Event()


def _signal_handler(sig, frame):
    logger.info("Received %s — initiating graceful shutdown", signal.Signals(sig).name)
    _shutdown_event.set()


# ── Helpers ───────────────────────────────────────────────────────────


def _upsert_scraped_reservation(db: StateDB, r: OpenTableReservation) -> None:
    """Ensure a scraped OpenTable reservation exists in the local DB."""
    existing = db.conn.execute(
        """SELECT 1 FROM bookings
           WHERE restaurant = ? AND booking_date = ? AND booking_time = ?
           AND status = 'confirmed'""",
        (r.restaurant_name, r.booking_date.isoformat(), r.booking_time),
    ).fetchone()
    if existing:
        return
    db.record_booking(
        restaurant=r.restaurant_name,
        booking_date=r.booking_date,
        booking_time=r.booking_time,
        party_size=r.party_size,
        confirmation_id=r.confirmation_id,
        source="scraped",
        notes="Imported from OpenTable account",
    )
    logger.info(
        "Imported reservation: %s on %s at %s",
        r.restaurant_name, r.booking_date, r.booking_time,
    )


def setup_logging(log_dir: Path, verbose: bool = False) -> None:
    """Configure logging to both stdout and a rotating log file."""
    log_dir.mkdir(parents=True, exist_ok=True)
    level = logging.DEBUG if verbose else logging.INFO

    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)-7s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    console = logging.StreamHandler(sys.stdout)
    console.setLevel(level)
    console.setFormatter(formatter)

    log_file = log_dir / f"butler-{date.today().isoformat()}.log"
    file_handler = logging.FileHandler(str(log_file))
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(formatter)

    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    root.addHandler(console)
    root.addHandler(file_handler)


def compute_target_date_for_booking(advance_days: int) -> date:
    """Compute the booking target date (single-shot / check mode).

    At pre-midnight (hour ≥ 23) we target the date that opens at
    the *upcoming* midnight.  Otherwise we target today's window.
    """
    now = now_cst()
    if now.hour >= 23:
        target = now.date() + timedelta(days=advance_days + 1)
        logger.debug(
            "compute_target_date: pre-midnight (hour=%d), advance=%d → %s (%s)",
            now.hour, advance_days, target, target.strftime("%A"),
        )
    else:
        target = now.date() + timedelta(days=advance_days)
        logger.debug(
            "compute_target_date: normal (hour=%d), advance=%d → %s (%s)",
            now.hour, advance_days, target, target.strftime("%A"),
        )
    return target


# ── Reservation sync ─────────────────────────────────────────────────


async def sync_reservations_with_db(
    page,
    db: StateDB,
    restaurant: RestaurantConfig,
) -> None:
    """Sync OpenTable reservations with local DB state."""
    logger.info("Syncing reservations for %s with OpenTable account…", restaurant.name)
    current = await reservations.fetch_upcoming_reservations(page)
    logger.info(
        "  OpenTable returned %d upcoming reservation(s) across all restaurants",
        len(current),
    )

    imported = 0
    for r in current:
        before = db.conn.execute("SELECT COUNT(*) FROM bookings").fetchone()[0]
        _upsert_scraped_reservation(db, r)
        after = db.conn.execute("SELECT COUNT(*) FROM bookings").fetchone()[0]
        if after > before:
            imported += 1
    if imported:
        logger.info("  Imported %d new reservation(s) into local DB", imported)

    ot_bookings = set()
    for r in current:
        if restaurant.name.lower() in r.restaurant_name.lower():
            ot_bookings.add((r.booking_date.isoformat(), r.booking_time))

    logger.info(
        "  Found %d OpenTable reservation(s) matching '%s'",
        len(ot_bookings), restaurant.name,
    )

    local_confirmed = db.get_confirmed_bookings(restaurant.name)
    logger.debug("  Local DB has %d confirmed booking(s) for %s", len(local_confirmed), restaurant.name)
    cancelled_count = 0
    for b in local_confirmed:
        key = (b["booking_date"], b["booking_time"])
        if key not in ot_bookings:
            bdate = date.fromisoformat(b["booking_date"])
            if bdate >= date.today():
                logger.info(
                    "  Booking on %s at %s not found on OpenTable — marking cancelled",
                    b["booking_date"], b["booking_time"],
                )
                db.sync_booking_status(
                    restaurant.name, bdate, b["booking_time"], "cancelled"
                )
                cancelled_count += 1
    if cancelled_count:
        logger.info("  Marked %d local booking(s) as cancelled", cancelled_count)
    logger.info("Reservation sync complete for %s", restaurant.name)


# ── Check mode (one-shot) ────────────────────────────────────────────


async def run_check(config: AppConfig) -> None:
    """Check mode: report current reservations, eligibility, and schedule."""
    browser = BrowserManager(headless=not config.headed)
    session_path = str(config.session_dir / "opentable_state.json")
    db = StateDB(config.data_dir / "butler.db")
    db.connect()

    try:
        await browser.start(storage_state=session_path)
        page = await browser.new_page()

        logged_in = await auth.ensure_logged_in(page, config.credentials)
        if logged_in:
            await browser.save_session(session_path)
        else:
            logger.error("Failed to log in to OpenTable")
            return

        current = await reservations.fetch_upcoming_reservations(page)
        logger.info("=== Current OpenTable Reservations ===")
        if not current:
            logger.info("  (none found)")
        for r in current:
            logger.info(
                "  %s — %s at %s (%d guests) [%s]",
                r.restaurant_name, r.booking_date, r.booking_time,
                r.party_size, r.status,
            )

        for r in current:
            _upsert_scraped_reservation(db, r)

        logger.info("=== Booking Eligibility ===")
        for rest in config.restaurants:
            target = compute_target_date_for_booking(rest.advance_days)
            day_name = target.strftime("%A").lower()

            logger.info("  %s:", rest.name)
            logger.info("    Next target date: %s (%s)", target, day_name)

            if day_name not in rest.day_preferences:
                logger.info(
                    "    SKIP: %s is not a preferred day (%s)",
                    day_name, rest.day_preferences,
                )
                continue

            allowed, reason = db.check_constraints(
                rest.name, target, rest.max_per_week, rest.max_per_month,
                rest.min_days_between,
            )
            if allowed:
                logger.info("    ELIGIBLE: Constraints OK")
            else:
                logger.info("    BLOCKED: %s", reason)

        logger.info("=== Local DB Confirmed Bookings ===")
        for rest in config.restaurants:
            confirmed = db.get_confirmed_bookings(rest.name)
            if not confirmed:
                logger.info("  %s: (none)", rest.name)
            for b in confirmed:
                logger.info(
                    "  %s — %s at %s (%d guests) [%s]",
                    rest.name, b["booking_date"], b["booking_time"],
                    b["party_size"], b["confirmation_id"] or "no-conf-id",
                )

        # Show upcoming schedule
        logger.info("=== Upcoming Schedule (next 7 nights) ===")
        jobs = plan_jobs(config, horizon_days=7)
        if not jobs:
            logger.info("  (no eligible nights in the next 7 days)")
        for job in jobs:
            logger.info(
                "  %s — target %s (%s) — wake %s",
                job.restaurant.name,
                job.target_date,
                job.target_date.strftime("%A"),
                job.wake_time.strftime("%Y-%m-%d %H:%M %Z"),
            )

        # Show active quests
        logger.info("=== Active Quests ===")
        quests = discover_quests()
        active_quests = [q for q in quests if not q.is_expired()]
        if not active_quests:
            logger.info("  (no active quests)")
        for q in active_quests:
            last_check = db.get_last_quest_check(q.id)
            check_count = db.get_quest_check_count(q.id)
            logger.info(
                "  %s — %r",
                q.id, q.description,
            )
            logger.info(
                "    Restaurants: %s",
                ", ".join(r.name for r in q.restaurants),
            )
            logger.info(
                "    Dates: %s",
                [d.isoformat() for d in q.active_dates()],
            )
            logger.info(
                "    Time: %s–%s | Party: %d | Poll: every %d min",
                q.time_range_start, q.time_range_end,
                q.party_size, q.poll_interval_minutes,
            )
            logger.info(
                "    Checks: %d | Last: %s | Expires: %s",
                check_count,
                last_check.strftime("%Y-%m-%d %H:%M") if last_check else "never",
                q.expires or "never",
            )

        expired_quests = [q for q in quests if q.is_expired()]
        if expired_quests:
            logger.info("  Expired quests (will be archived on next daemon run):")
            for q in expired_quests:
                logger.info("    %s — %r", q.id, q.description)

    finally:
        db.close()
        await browser.stop()


# ── Single booking attempt (one-shot) ────────────────────────────────


async def _execute_booking_job(
    job: ScheduledJob,
    page,
    db: StateDB,
    notifier: EmailNotifier,
    config: AppConfig,
) -> None:
    """Execute a single midnight_booking job."""
    import time as _time
    job_start = _time.monotonic()

    rest = job.restaurant
    target = job.target_date
    day_name = target.strftime("%A").lower()

    logger.info("━" * 60)
    logger.info("EXECUTING JOB: %s", job)
    logger.info("  Restaurant : %s", rest.name)
    logger.info("  Target date: %s (%s)", target, target.strftime("%A"))
    logger.info("  Party size : %d", rest.party_size)
    logger.info("  Time prefs : %s", rest.time_preferences)
    logger.info("  Dry run    : %s", config.dry_run)

    # ── Global blackout override ──────────────────────────────────
    if config.blackouts.is_blackout(target):
        reason = f"Target date {target.isoformat()} is blacked out by config"
        logger.info("SKIPPING job — %s", reason)
        notifier.notify_skipped(rest.name, target, reason)
        db.record_attempt(rest.name, target, "skipped", error_message=reason)
        elapsed = _time.monotonic() - job_start
        logger.info("Job completed (skipped) in %.1f s", elapsed)
        return

    # ── Sync reservations from OT ─────────────────────────────────
    logger.info("Phase 1/5: Syncing reservations from OpenTable")
    await sync_reservations_with_db(page, db, rest)

    # ── Check constraints ─────────────────────────────────────────
    logger.info("Phase 2/5: Checking booking constraints")
    allowed, reason = db.check_constraints(
        rest.name, target, rest.max_per_week, rest.max_per_month,
        rest.min_days_between,
    )
    if not allowed:
        logger.info("SKIPPING job — constraint violated: %s", reason)
        notifier.notify_skipped(rest.name, target, reason)
        db.record_attempt(rest.name, target, "skipped", error_message=reason)
        elapsed = _time.monotonic() - job_start
        logger.info("Job completed (skipped) in %.1f s", elapsed)
        return
    logger.info("Constraints OK — proceeding with booking attempt")

    # ── Pre-load the restaurant page ──────────────────────────────
    logger.info("Phase 3/5: Pre-loading restaurant page to warm browser")
    await booking.preload_restaurant_page(page, rest.url)

    # ── Precision-wait until exactly midnight ─────────────────────
    logger.info("Phase 4/5: Precision-waiting for midnight CST")
    await precision_wait_until_midnight()

    # ── Attempt booking ───────────────────────────────────────────
    logger.info("Phase 5/5: 🚀 Attempting booking NOW")
    booking_start = _time.monotonic()
    result = await booking.attempt_booking(
        page=page,
        restaurant_url=rest.url,
        restaurant_name=rest.name,
        target_date=target,
        time_preferences=rest.time_preferences,
        party_size=rest.party_size,
        dry_run=config.dry_run,
        seating_preference=rest.seating_preference,
        credentials=config.credentials,
    )
    booking_elapsed = _time.monotonic() - booking_start
    logger.info("Booking attempt took %.1f s", booking_elapsed)

    # ── Record and notify ─────────────────────────────────────────
    if result.success:
        if config.dry_run:
            logger.info("DRY RUN: Would have booked %s at %s", rest.name, result.booking_time)
            db.record_attempt(rest.name, target, "dry_run", target_time=result.booking_time)
        else:
            logger.info("✅ BOOKED: %s on %s at %s (confirmation: %s)",
                        rest.name, target, result.booking_time, result.confirmation_id)
            db.record_booking(
                restaurant=rest.name,
                booking_date=target,
                booking_time=result.booking_time or "",
                party_size=rest.party_size,
                confirmation_id=result.confirmation_id,
                source="auto",
            )
            db.record_attempt(rest.name, target, "success", target_time=result.booking_time)
            notifier.notify_booking_success(
                restaurant=rest.name,
                booking_date=target,
                booking_time=result.booking_time or "",
                party_size=rest.party_size,
                confirmation_id=result.confirmation_id,
            )
    else:
        logger.warning("❌ FAILED: %s — %s", rest.name, result.error)
        if result.screenshot_path:
            logger.info("  Debug screenshot saved: %s", result.screenshot_path)
        db.record_attempt(
            rest.name, target, "error",
            target_time=result.booking_time,
            error_message=result.error,
        )
        notifier.notify_booking_failure(
            rest.name,
            target,
            result.error or "Unknown error",
            screenshot_path=result.screenshot_path,
        )

    elapsed = _time.monotonic() - job_start
    logger.info("Job completed in %.1f s (result: %s)", elapsed, "SUCCESS" if result.success else "FAILED")


# ── Quest execution ───────────────────────────────────────────────────


async def _execute_quest_poll(
    quest: Quest,
    page,
    db: StateDB,
    notifier: EmailNotifier,
    config: AppConfig,
) -> None:
    """Execute a single quest poll — scan all restaurants/dates and book if found."""
    import time as _time

    job_start = _time.monotonic()

    logger.info("━" * 60)
    logger.info("QUEST POLL: %s — %r", quest.id, quest.description)
    logger.info("  Restaurants: %s", ", ".join(r.name for r in quest.restaurants))
    raw_dates = quest.active_dates()
    effective_dates = (
        [d for d in raw_dates if not config.blackouts.is_blackout(d)]
        if config.blackouts
        else raw_dates
    )
    logger.info("  Active dates: %s", [d.isoformat() for d in effective_dates])
    logger.info("  Time range: %s–%s", quest.time_range_start, quest.time_range_end)
    logger.info("  Party size: %d | Notify: %s", quest.party_size, quest.notify)

    total_checks = db.get_quest_check_count(quest.id)
    logger.info("  Previous checks: %d", total_checks)

    result = await scan_and_book_quest(
        page,
        quest,
        dry_run=config.dry_run,
        credentials=config.credentials,
        blackouts=config.blackouts,
    )

    # Record each restaurant/date combo as a quest check
    if result.found and result.restaurant_name and result.booking_date:
        # Record the successful check
        db.record_quest_check(
            quest_id=quest.id,
            restaurant=result.restaurant_name,
            target_date=result.booking_date,
            result="booked" if result.confirmation_id else "available",
            booked_time=result.booking_time,
        )

        if result.confirmation_id or (result.found and not result.error):
            # Quest fulfilled! Record the booking and notify
            logger.info(
                "🎯 QUEST FULFILLED: %s — %s at %s on %s",
                quest.id, result.restaurant_name, result.booking_time, result.booking_date,
            )

            # Record the booking in the main bookings table
            booking_id = db.record_booking(
                restaurant=result.restaurant_name,
                booking_date=result.booking_date,
                booking_time=result.booking_time or "",
                party_size=quest.party_size,
                confirmation_id=result.confirmation_id,
                source="quest",
                notes=f"Quest: {quest.id} — {quest.description}",
            )

            # Move quest file to completed/
            move_quest_file(quest, "completed")

            # Send notification
            if quest.notify:
                notifier.notify_quest_fulfilled(
                    quest_id=quest.id,
                    quest_description=quest.description,
                    restaurant=result.restaurant_name,
                    booking_date=result.booking_date,
                    booking_time=result.booking_time or "",
                    party_size=quest.party_size,
                    confirmation_id=result.confirmation_id,
                    checks_performed=total_checks + result.checks_performed,
                )
        elif result.error == "dry_run":
            logger.info(
                "DRY RUN: Quest %s would book %s at %s on %s",
                quest.id, result.restaurant_name, result.booking_time, result.booking_date,
            )
        else:
            # Found availability but booking uncertain
            logger.warning(
                "Quest %s: found availability but outcome uncertain — %s",
                quest.id, result.error,
            )
            if quest.notify:
                notifier.notify_quest_booking_failure(
                    quest_id=quest.id,
                    quest_description=quest.description,
                    restaurant=result.restaurant_name,
                    booking_date=result.booking_date,
                    booking_time=result.booking_time or "",
                    party_size=quest.party_size,
                    reason=result.error or "Unknown error",
                    screenshot_path=result.screenshot_path,
                )
    else:
        # No availability found — record a check for the overall quest
        db.record_quest_check(
            quest_id=quest.id,
            restaurant="(all)",
            target_date=quest.active_dates()[0] if quest.active_dates() else date.today(),
            result="no_availability",
            error_message=result.error,
        )
        logger.info(
            "Quest %s: no availability found (%d checks this poll, %d total)",
            quest.id, result.checks_performed, total_checks + result.checks_performed,
        )

    elapsed = _time.monotonic() - job_start
    logger.info("Quest poll completed in %.1f s", elapsed)


async def _handle_expired_quests(
    quests: list[Quest],
    db: StateDB,
    notifier: EmailNotifier,
) -> None:
    """Check for and handle expired quests."""
    for quest in quests:
        if quest.is_expired():
            logger.info(
                "Quest %r has expired (dates: %s, expires: %s)",
                quest.id,
                [d.isoformat() for d in quest.dates],
                quest.expires,
            )
            total_checks = db.get_quest_check_count(quest.id)

            # Move to expired/
            move_quest_file(quest, "expired")

            # Notify
            if quest.notify:
                notifier.notify_quest_expired(
                    quest_id=quest.id,
                    quest_description=quest.description,
                    checks_performed=total_checks,
                )


# ── Daemon main loop ─────────────────────────────────────────────────


async def run_daemon(config: AppConfig) -> None:
    """Run the butler as a long-lived daemon.

    The daemon:
    1. Plans upcoming jobs across all restaurants.
    2. Sleeps until the earliest job's wake-time.
    3. Authenticates / refreshes session.
    4. Executes the job.
    5. Loops forever.
    """
    logger.info("═" * 60)
    logger.info("  Restaurant butler — Daemon Mode")
    logger.info("═" * 60)
    logger.info(
        "Monitoring %d restaurant(s): %s",
        len(config.restaurants),
        ", ".join(r.name for r in config.restaurants),
    )
    for r in config.restaurants:
        logger.info(
            "  • %s — advance=%dd, times=%s, days=%s, party=%d, "
            "max/wk=%d, max/mo=%d, gap=%dd, cc=%s",
            r.name, r.advance_days, r.time_preferences, r.day_preferences,
            r.party_size, r.max_per_week, r.max_per_month,
            r.min_days_between, r.requires_credit_card,
        )
    logger.info("Dry run: %s | Headed: %s", config.dry_run, config.headed)

    browser: Optional[BrowserManager] = None
    session_path = str(config.session_dir / "opentable_state.json")
    db = StateDB(config.data_dir / "butler.db")
    db.connect()
    notifier = EmailNotifier(config.email)
    last_gc_day: Optional[date] = None

    try:
        while not _shutdown_event.is_set():
            # ── Maintenance / GC (once per day) ───────────────────
            today = now_cst().date()
            if last_gc_day != today:
                try:
                    run_garbage_collection(config, db)
                except Exception:
                    logger.exception("Garbage collection failed (continuing)")
                last_gc_day = today

            # ── Plan snipe jobs ───────────────────────────────────
            snipe_jobs = plan_jobs(config, horizon_days=7)

            # ── Discover and plan quests ──────────────────────────
            quests = discover_quests()
            active_quests = [q for q in quests if not q.is_expired()]
            expired_quests = [q for q in quests if q.is_expired()]

            # Handle any expired quests (move files, notify)
            if expired_quests:
                await _handle_expired_quests(expired_quests, db, notifier)

            quest_jobs = plan_quest_polls(active_quests, db)

            # ── Merge all jobs and find the next one ──────────────
            all_jobs = sorted(snipe_jobs + quest_jobs)

            if not all_jobs:
                logger.info(
                    "No snipe jobs or quest polls pending — "
                    "sleeping until tomorrow and re-planning"
                )
                tomorrow = now_cst().replace(
                    hour=0, minute=5, second=0, microsecond=0
                ) + timedelta(days=1)
                await _interruptible_sleep(tomorrow)
                continue

            next_job = all_jobs[0]
            logger.info("Next job: %s", next_job)

            # Log upcoming schedule summary
            snipe_count = sum(1 for j in all_jobs if j.job_type == "midnight_booking")
            quest_count = sum(1 for j in all_jobs if j.job_type == "quest_poll")
            logger.info(
                "Upcoming: %d snipe job(s) + %d quest poll(s) = %d total",
                snipe_count, quest_count, len(all_jobs),
            )
            for j in all_jobs[:10]:
                if j.job_type == "quest_poll":
                    logger.info(
                        "  [quest] %s — wake %s",
                        j.quest.id if j.quest else "?",
                        j.wake_time.strftime("%Y-%m-%d %H:%M %Z"),
                    )
                else:
                    logger.info(
                        "  [snipe] %s — %s (%s) — wake %s",
                        j.restaurant.name,
                        j.target_date,
                        j.target_date.strftime("%A"),
                        j.wake_time.strftime("%Y-%m-%d %H:%M %Z"),
                    )

            # ── Sleep until wake-time ─────────────────────────────
            await _interruptible_sleep(next_job.wake_time)

            if _shutdown_event.is_set():
                break

            # ── Authenticate ──────────────────────────────────────
            logger.info("⏰ Waking up — job type: %s", next_job.job_type)
            logger.info("Launching browser and authenticating with OpenTable…")
            if browser is not None:
                await browser.stop()
            browser = BrowserManager(headless=not config.headed)
            await browser.start(storage_state=session_path)
            page = await browser.new_page()

            logged_in = await auth.ensure_logged_in(page, config.credentials)
            if logged_in:
                logger.info("Authentication successful — saving session")
                await browser.save_session(session_path)
            else:
                logger.error("Failed to log in to OpenTable — skipping current work batch")
                if next_job.job_type == "midnight_booking":
                    notifier.notify_booking_failure(
                        next_job.restaurant.name,
                        next_job.target_date,
                        "Failed to log in to OpenTable",
                    )
                    db.record_attempt(
                        next_job.restaurant.name,
                        next_job.target_date,
                        "error",
                        error_message="Login failed",
                    )
                await browser.stop()
                browser = None
                continue

            # ── Execute quest polls that are due NOW ──────────────
            now = now_cst()
            due_quests = [
                j for j in all_jobs
                if j.job_type == "quest_poll" and j.wake_time <= now
            ]
            if due_quests:
                logger.info("%d quest poll(s) due now", len(due_quests))
                for qj in due_quests:
                    if _shutdown_event.is_set():
                        break
                    try:
                        await _execute_quest_poll(
                            qj.quest, page, db, notifier, config  # type: ignore[arg-type]
                        )
                    except Exception:
                        logger.exception(
                            "Unhandled error executing quest poll for %s",
                            qj.quest.id if qj.quest else "?",
                        )

            # ── Execute snipe jobs for this midnight window ───────
            if next_job.job_type == "midnight_booking":
                current_midnight = next_job.execute_time
                batch = [
                    j for j in snipe_jobs
                    if j.execute_time == current_midnight
                ]
                logger.info(
                    "%d snipe job(s) scheduled for midnight %s",
                    len(batch),
                    current_midnight.strftime("%Y-%m-%d %H:%M %Z"),
                )

                for job in batch:
                    if _shutdown_event.is_set():
                        break
                    try:
                        await _execute_booking_job(job, page, db, notifier, config)
                    except Exception:
                        logger.exception(
                            "Unhandled error executing job for %s on %s",
                            job.restaurant.name,
                            job.target_date,
                        )
                        db.record_attempt(
                            job.restaurant.name,
                            job.target_date,
                            "error",
                            error_message="Unhandled exception — see logs",
                        )

            # ── Clean up browser for the sleep period ─────────────
            logger.info("Work batch complete — shutting down browser")
            await browser.stop()
            browser = None

            # Brief pause before re-planning
            if next_job.job_type == "midnight_booking":
                logger.info("Pausing 60 s before re-planning (letting clock advance past midnight)")
                await asyncio.sleep(60)
            else:
                # Quest polls don't need the midnight delay
                logger.info("Pausing 10 s before re-planning")
                await asyncio.sleep(10)

    except asyncio.CancelledError:
        logger.info("Daemon cancelled")
    finally:
        if browser is not None:
            await browser.stop()
        db.close()
        logger.info("Daemon shut down cleanly")


async def _interruptible_sleep(until: datetime) -> None:
    """Sleep until *until*, waking on shutdown signal or heartbeat interval."""
    while not _shutdown_event.is_set():
        remaining = (until - now_cst()).total_seconds()
        if remaining <= 0:
            return

        chunk = min(remaining, 900)  # heartbeat every 15 min
        if chunk > 60:
            wake_str = until.strftime("%Y-%m-%d %H:%M:%S %Z")
            logger.info(
                "💤 Sleeping — next event in %.0f min (%s)",
                remaining / 60, wake_str,
            )

        # Use wait() with timeout so we wake on shutdown signal
        try:
            await asyncio.wait_for(
                _shutdown_event.wait(), timeout=chunk
            )
            # If we get here, the shutdown event was set
            return
        except asyncio.TimeoutError:
            # Normal — just looping back for heartbeat
            continue


# ── One-shot booking (--once) ─────────────────────────────────────────


async def run_once(config: AppConfig) -> None:
    """Execute a single booking cycle and exit (like the old run_book)."""
    browser = BrowserManager(headless=not config.headed)
    session_path = str(config.session_dir / "opentable_state.json")
    db = StateDB(config.data_dir / "butler.db")
    db.connect()
    notifier = EmailNotifier(config.email)

    try:
        await browser.start(storage_state=session_path)
        page = await browser.new_page()

        logged_in = await auth.ensure_logged_in(page, config.credentials)
        if logged_in:
            await browser.save_session(session_path)
        if not logged_in:
            logger.error("Failed to log in to OpenTable — aborting")
            for rest in config.restaurants:
                target = compute_target_date_for_booking(rest.advance_days)
                notifier.notify_booking_failure(
                    rest.name, target, "Failed to log in to OpenTable"
                )
                db.record_attempt(rest.name, target, "error", error_message="Login failed")
            return

        # Build jobs for tonight and execute immediately
        jobs = plan_jobs(config, horizon_days=1)
        if not jobs:
            logger.info("No eligible jobs for tonight — nothing to do")
            return

        for job in jobs:
            try:
                await _execute_booking_job(job, page, db, notifier, config)
            except Exception:
                logger.exception(
                    "Error executing job for %s", job.restaurant.name
                )

    finally:
        db.close()
        await browser.stop()


# ── CLI ───────────────────────────────────────────────────────────────


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="restaurant-butler",
        description="Automated OpenTable reservation booking daemon",
    )
    parser.add_argument(
        "--config",
        default="config",
        help=(
            "Path to config directory (default: config/) containing global.yaml + sniper.yaml, "
            "or a legacy single YAML file"
        ),
    )

    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--check",
        action="store_true",
        help="Check mode: report reservations, eligibility, and schedule, then exit",
    )
    mode.add_argument(
        "--once",
        action="store_true",
        help="One-shot mode: run a single booking cycle then exit",
    )

    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Go through booking flow but stop before confirming",
    )
    parser.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="Enable verbose (DEBUG) logging",
    )
    parser.add_argument(
        "--headed",
        action="store_true",
        help="Run browser in headed mode (visible window)",
    )
    return parser.parse_args()


def main() -> None:
    # ── Check for quest subcommand first ──────────────────────────
    # If the first positional arg is "quest", hand off to quest CLI
    if len(sys.argv) > 1 and sys.argv[1] == "quest":
        from .quest_cli import quest_cli_main
        quest_cli_main(sys.argv[2:])
        return

    args = parse_args()
    config = load_config(config_path=args.config)
    config.dry_run = args.dry_run
    config.headed = args.headed

    setup_logging(config.log_dir, verbose=args.verbose)

    logger.info("Python %s | Config: %s", sys.version.split()[0], args.config)

    if not config.credentials.email:
        logger.error("OPENTABLE_EMAIL not set in .env — exiting")
        sys.exit(1)

    logger.info(
        "OpenTable account: %s | IMAP user: %s",
        config.credentials.email,
        config.credentials.imap_user or "(not set)",
    )

    if not config.credentials.imap_password:
        logger.warning(
            "IMAP password not configured — session restore will be attempted, "
            "but fresh OTP login will fail if needed."
        )

    # Register signal handlers for graceful shutdown
    signal.signal(signal.SIGINT, _signal_handler)
    signal.signal(signal.SIGTERM, _signal_handler)

    if args.check:
        logger.info("Restaurant butler — check mode")
        asyncio.run(run_check(config))
    elif args.once:
        logger.info("Restaurant butler — one-shot mode")
        asyncio.run(run_once(config))
    else:
        logger.info("Restaurant butler — daemon mode (Ctrl+C or SIGTERM to stop)")
        asyncio.run(run_daemon(config))

    logger.info("Restaurant butler finished")


if __name__ == "__main__":
    main()
