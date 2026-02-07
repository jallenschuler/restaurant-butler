"""Internal daemon scheduler — heartbeat, job planning, and precision timing.

The butler runs as a **long-lived process**.  This module owns the main event
loop that decides *what* to do and *when*, sleeps between jobs, and dispatches
work at the right moment.

Architecture
────────────
1. On startup (and after every job) the scheduler computes the next set of
   pending *jobs* across all configured restaurants.
2. It also discovers active *quests* and plans periodic poll checks.
3. It sleeps until the earliest job's wake-time (with periodic heartbeat
   log messages so operators know the process is alive).
4. At wake-time it hands the job off to the booking engine.
5. Loop forever.

Job types
─────────
``midnight_booking``  – the restaurant releases inventory at midnight CST;
                        wake 2 min early, precision-wait, then race to book.
``quest_poll``        – periodically check availability for a quest request.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Optional

import zoneinfo

from .config import AppConfig, RestaurantConfig
from .quest import Quest
from .state import StateDB

logger = logging.getLogger(__name__)

CST = zoneinfo.ZoneInfo("America/Chicago")

# How far before the event to wake up and prepare (seconds)
PRE_WAKE_BUFFER = 120  # 2 minutes

# Heartbeat interval while sleeping (seconds)
HEARTBEAT_INTERVAL = 900  # 15 minutes


# ── Timezone helpers ──────────────────────────────────────────────────


def now_cst() -> datetime:
    """Current time in Central Time (CST/CDT)."""
    return datetime.now(CST)


def today_cst() -> date:
    """Current date in Central Time."""
    return now_cst().date()


# ── Job data model ────────────────────────────────────────────────────


@dataclass(order=True)
class ScheduledJob:
    """A single scheduled action the daemon will execute."""

    # Sort key — earliest wake_time first
    wake_time: datetime
    execute_time: datetime = field(compare=False)
    job_type: str = field(compare=False)
    restaurant: RestaurantConfig = field(compare=False, repr=False)
    target_date: date = field(compare=False)
    reason: str = field(compare=False, default="")
    quest: Optional[Quest] = field(compare=False, default=None, repr=False)

    def __repr__(self) -> str:
        if self.job_type == "quest_poll":
            return (
                f"Job(quest_poll, {self.quest.id!r}, "  # type: ignore[union-attr]
                f"wake={self.wake_time.strftime('%Y-%m-%d %H:%M:%S %Z')})"
            )
        return (
            f"Job({self.job_type}, {self.restaurant.name!r}, "
            f"target={self.target_date}, "
            f"wake={self.wake_time.strftime('%Y-%m-%d %H:%M:%S %Z')}, "
            f"exec={self.execute_time.strftime('%H:%M:%S')})"
        )


# ── Job planning ──────────────────────────────────────────────────────


def compute_next_midnight(after: Optional[datetime] = None) -> datetime:
    """Return the next midnight CST strictly after *after* (default: now)."""
    ref = after or now_cst()
    tomorrow_midnight = (ref + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return tomorrow_midnight


def compute_target_date(midnight: datetime, advance_days: int) -> date:
    """The booking date that opens at the given *midnight*.

    When midnight arrives on day D+1 the newly available date is
    ``(D+1).date() + advance_days``.
    """
    return midnight.date() + timedelta(days=advance_days)


def plan_jobs(
    config: AppConfig,
    horizon_days: int = 7,
) -> list[ScheduledJob]:
    """Scan all restaurants and build a list of upcoming jobs.

    Looks up to *horizon_days* midnights ahead and creates a
    ``midnight_booking`` job for each (restaurant, night) where the
    target date lands on a preferred day.

    The returned list is sorted by ``wake_time`` (earliest first).
    """
    now = now_cst()
    jobs: list[ScheduledJob] = []

    logger.info(
        "Planning jobs: %d restaurant(s), horizon=%d days, now=%s",
        len(config.restaurants),
        horizon_days,
        now.strftime("%Y-%m-%d %H:%M:%S %Z"),
    )

    for rest in config.restaurants:
        logger.debug("  Planning for %s (advance=%dd, days=%s)",
                      rest.name, rest.advance_days, rest.day_preferences)
        for offset in range(horizon_days):
            # The midnight that is *offset* nights away
            candidate = compute_next_midnight(
                now + timedelta(days=offset) if offset > 0 else now
            )
            # Avoid duplicates when called right before midnight
            if offset == 0 and candidate <= now:
                candidate += timedelta(days=1)

            target = compute_target_date(candidate, rest.advance_days)
            day_name = target.strftime("%A").lower()

            if day_name not in rest.day_preferences:
                logger.debug(
                    "    Skip midnight %s → target %s (%s) — "
                    "not a preferred day (want %s)",
                    candidate.strftime("%m-%d"),
                    target,
                    day_name,
                    ", ".join(rest.day_preferences),
                )
                continue

            if config.blackouts.is_blackout(target):
                logger.info(
                    "    Skip midnight %s → target %s (%s) — blacked out by config",
                    candidate.strftime("%m-%d"),
                    target,
                    target.strftime("%A"),
                )
                continue

            wake = candidate - timedelta(seconds=PRE_WAKE_BUFFER)

            # Only include jobs that are still in the future
            if wake <= now:
                logger.debug(
                    "    Skip midnight %s → target %s (%s) — "
                    "wake time %s already in the past",
                    candidate.strftime("%m-%d"),
                    target,
                    day_name,
                    wake.strftime("%H:%M:%S"),
                )
                continue

            logger.info(
                "  Planned: %s → %s (%s) — wake %s, execute %s",
                rest.name,
                target,
                target.strftime("%A"),
                wake.strftime("%Y-%m-%d %H:%M %Z"),
                candidate.strftime("%H:%M:%S %Z"),
            )
            jobs.append(
                ScheduledJob(
                    wake_time=wake,
                    execute_time=candidate,
                    job_type="midnight_booking",
                    restaurant=rest,
                    target_date=target,
                )
            )

    jobs.sort()
    logger.info("Planning complete: %d snipe job(s) scheduled in the next %d days", len(jobs), horizon_days)
    return jobs


# ── Quest poll planning ──────────────────────────────────────────────


def plan_quest_polls(
    quests: list[Quest],
    db: StateDB,
) -> list[ScheduledJob]:
    """Build a list of upcoming quest poll jobs.

    For each active (non-expired) quest, computes the next poll time
    based on its ``poll_interval_minutes`` and the last check time in
    the database.  Quests that have never been checked are due immediately.

    Returns a sorted list of ``ScheduledJob`` objects with
    ``job_type='quest_poll'``.
    """
    now = now_cst()
    jobs: list[ScheduledJob] = []

    if not quests:
        return jobs

    logger.info("Planning quest polls for %d active quest(s)", len(quests))

    # Provide a dummy RestaurantConfig for the ScheduledJob (quest jobs
    # don't use the restaurant field, but the dataclass requires it)
    _dummy_rest = RestaurantConfig(name="", url="")

    for quest in quests:
        if quest.is_expired():
            logger.info("  Quest %r is expired — skipping poll planning", quest.id)
            continue

        last_check = db.get_last_quest_check(quest.id)
        if last_check is None:
            # Never checked — due now
            poll_time = now
            logger.info(
                "  Quest %r — never checked, due NOW",
                quest.id,
            )
        else:
            # Make last_check timezone-aware if it isn't
            if last_check.tzinfo is None:
                last_check = last_check.replace(tzinfo=CST)
            poll_time = last_check + timedelta(minutes=quest.poll_interval_minutes)
            if poll_time <= now:
                logger.info(
                    "  Quest %r — last check %s, interval %d min → overdue, due NOW",
                    quest.id,
                    last_check.strftime("%H:%M"),
                    quest.poll_interval_minutes,
                )
                poll_time = now
            else:
                remaining = (poll_time - now).total_seconds() / 60
                logger.info(
                    "  Quest %r — last check %s, next poll in %.0f min at %s",
                    quest.id,
                    last_check.strftime("%H:%M"),
                    remaining,
                    poll_time.strftime("%H:%M %Z"),
                )

        jobs.append(
            ScheduledJob(
                wake_time=poll_time,
                execute_time=poll_time,
                job_type="quest_poll",
                restaurant=_dummy_rest,
                target_date=now.date(),  # not meaningful for quests
                quest=quest,
            )
        )

    jobs.sort()
    logger.info("Quest planning: %d poll job(s) queued", len(jobs))
    return jobs


# ── Precision wait ────────────────────────────────────────────────────


async def sleep_until(target: datetime) -> None:
    """Sleep until *target*, with heartbeat logging every 15 min."""
    logger.info("sleep_until: target=%s", target.strftime("%Y-%m-%d %H:%M:%S %Z"))
    while True:
        remaining = (target - now_cst()).total_seconds()
        if remaining <= 0:
            logger.info("sleep_until: target reached (overshot by %.1f ms)", abs(remaining) * 1000)
            return
        if remaining > HEARTBEAT_INTERVAL:
            next_event = target.strftime("%Y-%m-%d %H:%M:%S %Z")
            logger.info(
                "💤 Sleeping — next event in %.0f min (%s)",
                remaining / 60,
                next_event,
            )
            await asyncio.sleep(min(remaining, HEARTBEAT_INTERVAL))
        else:
            # Final stretch — just sleep the remainder
            logger.info("Waking in %.1f seconds for %s", remaining, target.strftime("%H:%M:%S %Z"))
            await asyncio.sleep(remaining)
            return


async def precision_wait_until_midnight() -> None:
    """Two-phase wait for exact midnight CST (coarse sleep + busy-loop)."""
    target = compute_next_midnight()
    remaining = (target - now_cst()).total_seconds()

    logger.info(
        "Precision wait: target midnight=%s, remaining=%.1f s",
        target.strftime("%Y-%m-%d %H:%M:%S %Z"), remaining,
    )

    if remaining <= 0:
        logger.info("Already past midnight — proceeding immediately")
        return

    # Phase 1: coarse sleep — leave 0.5 s for the busy-loop
    coarse = max(0, remaining - 0.5)
    if coarse > 0:
        logger.debug("Phase 1 (coarse sleep): %.3f s", coarse)
        await asyncio.sleep(coarse)

    # Phase 2: busy-loop for sub-millisecond precision
    logger.debug("Phase 2 (busy-loop): starting precision spin")
    target_epoch = target.timestamp()
    while time.time() < target_epoch:
        await asyncio.sleep(0.001)

    overshoot = (time.time() - target_epoch) * 1000
    logger.info("🕛 Midnight reached! (+%.1f ms overshoot)", overshoot)


# ── Seconds helper (kept for backward compat with main.py) ───────────


def seconds_until_midnight_cst() -> float:
    """Seconds remaining until the next midnight CST."""
    return (compute_next_midnight() - now_cst()).total_seconds()


async def wait_until_midnight() -> None:
    """Legacy alias for precision_wait_until_midnight."""
    await precision_wait_until_midnight()
