"""SQLite state management for tracking bookings, attempts, and constraints."""

from __future__ import annotations

import logging
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS bookings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    restaurant TEXT NOT NULL,
    booking_date TEXT NOT NULL,      -- YYYY-MM-DD
    booking_time TEXT NOT NULL,      -- HH:MM
    party_size INTEGER NOT NULL,
    confirmation_id TEXT,
    status TEXT NOT NULL DEFAULT 'confirmed',  -- confirmed, cancelled, completed
    source TEXT NOT NULL DEFAULT 'auto',       -- auto, manual, quest
    booked_at TEXT NOT NULL,         -- ISO timestamp
    cancelled_at TEXT,
    notes TEXT
);

CREATE TABLE IF NOT EXISTS attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    restaurant TEXT NOT NULL,
    target_date TEXT NOT NULL,
    target_time TEXT,
    result TEXT NOT NULL,            -- success, no_availability, error, skipped
    error_message TEXT,
    attempted_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS quest_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    quest_id TEXT NOT NULL,
    restaurant TEXT NOT NULL,
    target_date TEXT NOT NULL,       -- YYYY-MM-DD
    result TEXT NOT NULL,            -- available, no_availability, booked, error, expired
    booked_time TEXT,                -- HH:MM if booked
    error_message TEXT,
    checked_at TEXT NOT NULL         -- ISO timestamp
);

CREATE INDEX IF NOT EXISTS idx_bookings_restaurant_date
    ON bookings (restaurant, booking_date);
CREATE INDEX IF NOT EXISTS idx_bookings_status
    ON bookings (status);
CREATE INDEX IF NOT EXISTS idx_attempts_restaurant_date
    ON attempts (restaurant, target_date);
CREATE INDEX IF NOT EXISTS idx_quest_checks_quest
    ON quest_checks (quest_id, checked_at);
"""


class StateDB:
    """Manages booking state and attempt history in SQLite."""

    def __init__(self, db_path: str | Path = "data/butler.db") -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn: Optional[sqlite3.Connection] = None

    def connect(self) -> None:
        """Open the database connection and initialize schema."""
        self._conn = sqlite3.connect(str(self.db_path))
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        self._conn.commit()
        logger.info("State DB connected at %s", self.db_path)

    def close(self) -> None:
        if self._conn:
            self._conn.close()
            self._conn = None

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("Database not connected. Call connect() first.")
        return self._conn

    # ── Bookings ──────────────────────────────────────────────────────

    def record_booking(
        self,
        restaurant: str,
        booking_date: date,
        booking_time: str,
        party_size: int,
        confirmation_id: Optional[str] = None,
        source: str = "auto",
        notes: Optional[str] = None,
    ) -> int:
        """Record a successful booking. Returns the row id."""
        cur = self.conn.execute(
            """INSERT INTO bookings
               (restaurant, booking_date, booking_time, party_size,
                confirmation_id, status, source, booked_at, notes)
               VALUES (?, ?, ?, ?, ?, 'confirmed', ?, ?, ?)""",
            (
                restaurant,
                booking_date.isoformat(),
                booking_time,
                party_size,
                confirmation_id,
                source,
                datetime.now().isoformat(),
                notes,
            ),
        )
        self.conn.commit()
        logger.info(
            "Recorded booking: %s on %s at %s (confirmation: %s)",
            restaurant,
            booking_date,
            booking_time,
            confirmation_id,
        )
        return cur.lastrowid  # type: ignore[return-value]

    def cancel_booking(self, booking_id: int) -> None:
        """Mark a booking as cancelled."""
        self.conn.execute(
            """UPDATE bookings
               SET status = 'cancelled', cancelled_at = ?
               WHERE id = ?""",
            (datetime.now().isoformat(), booking_id),
        )
        self.conn.commit()
        logger.info("Cancelled booking id=%d", booking_id)

    def sync_booking_status(
        self, restaurant: str, booking_date: date, booking_time: str, new_status: str
    ) -> None:
        """Update the status of a booking (e.g. from confirmed to cancelled)."""
        self.conn.execute(
            """UPDATE bookings SET status = ?,
               cancelled_at = CASE WHEN ? = 'cancelled' THEN ? ELSE cancelled_at END
               WHERE restaurant = ? AND booking_date = ? AND booking_time = ?
               AND status = 'confirmed'""",
            (
                new_status,
                new_status,
                datetime.now().isoformat(),
                restaurant,
                booking_date.isoformat(),
                booking_time,
            ),
        )
        self.conn.commit()

    def get_confirmed_bookings(self, restaurant: str) -> list[sqlite3.Row]:
        """Get all confirmed (non-cancelled) bookings for a restaurant."""
        return self.conn.execute(
            """SELECT * FROM bookings
               WHERE restaurant = ? AND status = 'confirmed'
               ORDER BY booking_date""",
            (restaurant,),
        ).fetchall()

    def get_bookings_in_week(self, restaurant: str, target_date: date) -> list[sqlite3.Row]:
        """Get confirmed bookings in the same ISO week as target_date."""
        # ISO week: Monday=1 through Sunday=7
        iso_year, iso_week, _ = target_date.isocalendar()
        # Find Monday of that week
        monday = target_date - timedelta(days=target_date.weekday())
        sunday = monday + timedelta(days=6)
        return self.conn.execute(
            """SELECT * FROM bookings
               WHERE restaurant = ? AND status = 'confirmed'
               AND booking_date >= ? AND booking_date <= ?""",
            (restaurant, monday.isoformat(), sunday.isoformat()),
        ).fetchall()

    def get_bookings_in_month(self, restaurant: str, target_date: date) -> list[sqlite3.Row]:
        """Get confirmed bookings in the same month as target_date."""
        month_start = target_date.replace(day=1)
        if target_date.month == 12:
            month_end = target_date.replace(year=target_date.year + 1, month=1, day=1)
        else:
            month_end = target_date.replace(month=target_date.month + 1, day=1)
        month_end -= timedelta(days=1)
        return self.conn.execute(
            """SELECT * FROM bookings
               WHERE restaurant = ? AND status = 'confirmed'
               AND booking_date >= ? AND booking_date <= ?""",
            (restaurant, month_start.isoformat(), month_end.isoformat()),
        ).fetchall()

    def get_nearest_booking(
        self, restaurant: str, target_date: date
    ) -> Optional[sqlite3.Row]:
        """Return the confirmed booking closest to *target_date* (before or after)."""
        row = self.conn.execute(
            """SELECT *, ABS(julianday(booking_date) - julianday(?)) AS dist
               FROM bookings
               WHERE restaurant = ? AND status = 'confirmed'
               ORDER BY dist
               LIMIT 1""",
            (target_date.isoformat(), restaurant),
        ).fetchone()
        return row

    def check_constraints(
        self,
        restaurant: str,
        target_date: date,
        max_per_week: int,
        max_per_month: int,
        min_days_between: int = 0,
    ) -> tuple[bool, str]:
        """Check if booking on target_date would violate constraints.

        Returns (is_allowed, reason).
        """
        logger.info(
            "Checking constraints for %s on %s "
            "(max/wk=%d, max/mo=%d, min_gap=%dd)",
            restaurant, target_date, max_per_week, max_per_month, min_days_between,
        )

        # ── Weekly cap ────────────────────────────────────────────────
        week_bookings = self.get_bookings_in_week(restaurant, target_date)
        logger.info(
            "  Weekly check: %d existing booking(s) in week of %s (max %d)",
            len(week_bookings), target_date, max_per_week,
        )
        for b in week_bookings:
            logger.debug("    • %s at %s", b["booking_date"], b["booking_time"])
        if len(week_bookings) >= max_per_week:
            reason = (
                f"Already have {len(week_bookings)} booking(s) in the week of "
                f"{target_date.isoformat()} (max {max_per_week})"
            )
            logger.info("  ❌ BLOCKED: %s", reason)
            return False, reason

        # ── Monthly cap ──────────────────────────────────────────────
        month_bookings = self.get_bookings_in_month(restaurant, target_date)
        logger.info(
            "  Monthly check: %d existing booking(s) in %s (max %d)",
            len(month_bookings), target_date.strftime("%B %Y"), max_per_month,
        )
        for b in month_bookings:
            logger.debug("    • %s at %s", b["booking_date"], b["booking_time"])
        if len(month_bookings) >= max_per_month:
            reason = (
                f"Already have {len(month_bookings)} booking(s) in "
                f"{target_date.strftime('%B %Y')} (max {max_per_month})"
            )
            logger.info("  ❌ BLOCKED: %s", reason)
            return False, reason

        # ── Minimum gap between reservations ─────────────────────────
        if min_days_between > 0:
            nearest = self.get_nearest_booking(restaurant, target_date)
            if nearest:
                nearest_date = date.fromisoformat(nearest["booking_date"])
                gap = abs((target_date - nearest_date).days)
                logger.info(
                    "  Gap check: nearest booking is %s (%d day(s) away, min %d)",
                    nearest_date, gap, min_days_between,
                )
                if gap < min_days_between:
                    reason = (
                        f"Only {gap} day(s) between {target_date.isoformat()} and "
                        f"existing reservation on {nearest_date.isoformat()} "
                        f"(min {min_days_between})"
                    )
                    logger.info("  ❌ BLOCKED: %s", reason)
                    return False, reason
            else:
                logger.info("  Gap check: no existing bookings found — OK")
        else:
            logger.debug("  Gap check: skipped (min_days_between=0)")

        logger.info("  ✅ All constraints passed")
        return True, "OK"

    # ── Attempts ──────────────────────────────────────────────────────

    def record_attempt(
        self,
        restaurant: str,
        target_date: date,
        result: str,
        target_time: Optional[str] = None,
        error_message: Optional[str] = None,
    ) -> None:
        """Record a booking attempt (success or failure)."""
        self.conn.execute(
            """INSERT INTO attempts
               (restaurant, target_date, target_time, result, error_message, attempted_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                restaurant,
                target_date.isoformat(),
                target_time,
                result,
                error_message,
                datetime.now().isoformat(),
            ),
        )
        self.conn.commit()
        logger.info(
            "Recorded attempt: %s on %s → %s%s",
            restaurant, target_date, result,
            f" ({error_message})" if error_message else "",
        )

    def prune_attempts(self, keep_days: int) -> int:
        """Delete attempt history older than *keep_days* days. Returns rows deleted."""
        if keep_days <= 0:
            return 0
        cutoff = (datetime.now() - timedelta(days=keep_days)).isoformat()
        cur = self.conn.execute(
            "DELETE FROM attempts WHERE attempted_at < ?",
            (cutoff,),
        )
        self.conn.commit()
        deleted = cur.rowcount or 0
        if deleted:
            logger.info("Pruned %d attempt history row(s) older than %d days", deleted, keep_days)
        return deleted

    def get_recent_attempts(
        self, restaurant: str, limit: int = 20
    ) -> list[sqlite3.Row]:
        """Get recent booking attempts for a restaurant."""
        return self.conn.execute(
            """SELECT * FROM attempts
               WHERE restaurant = ?
               ORDER BY attempted_at DESC
               LIMIT ?""",
            (restaurant, limit),
        ).fetchall()

    # ── Quest tracking ────────────────────────────────────────────────

    def record_quest_check(
        self,
        quest_id: str,
        restaurant: str,
        target_date: date,
        result: str,
        booked_time: Optional[str] = None,
        error_message: Optional[str] = None,
    ) -> None:
        """Record a quest availability check."""
        self.conn.execute(
            """INSERT INTO quest_checks
               (quest_id, restaurant, target_date, result, booked_time,
                error_message, checked_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                quest_id,
                restaurant,
                target_date.isoformat(),
                result,
                booked_time,
                error_message,
                datetime.now().isoformat(),
            ),
        )
        self.conn.commit()
        logger.info(
            "Quest check: %s/%s on %s → %s%s",
            quest_id, restaurant, target_date, result,
            f" (booked {booked_time})" if booked_time else "",
        )

    def prune_quest_checks(self, keep_days: int) -> int:
        """Delete quest check history older than *keep_days* days. Returns rows deleted."""
        if keep_days <= 0:
            return 0
        cutoff = (datetime.now() - timedelta(days=keep_days)).isoformat()
        cur = self.conn.execute(
            "DELETE FROM quest_checks WHERE checked_at < ?",
            (cutoff,),
        )
        self.conn.commit()
        deleted = cur.rowcount or 0
        if deleted:
            logger.info("Pruned %d quest check history row(s) older than %d days", deleted, keep_days)
        return deleted

    def get_last_quest_check(self, quest_id: str) -> Optional[datetime]:
        """Return the timestamp of the last check for a quest, or None."""
        row = self.conn.execute(
            """SELECT checked_at FROM quest_checks
               WHERE quest_id = ?
               ORDER BY checked_at DESC
               LIMIT 1""",
            (quest_id,),
        ).fetchone()
        if row:
            return datetime.fromisoformat(row["checked_at"])
        return None

    def get_quest_check_count(self, quest_id: str) -> int:
        """Return the total number of checks for a quest."""
        row = self.conn.execute(
            "SELECT COUNT(*) FROM quest_checks WHERE quest_id = ?",
            (quest_id,),
        ).fetchone()
        return row[0] if row else 0
