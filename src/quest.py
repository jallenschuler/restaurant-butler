"""Quest system — one-off booking requests that poll for availability.

A *quest* is a background task: "find me a table at one of these
restaurants on one of these dates within this time range."  The daemon
polls periodically and books the first match.

Quest lifecycle::

    (YAML file created) → searching → fulfilled | expired | cancelled

Quests live as YAML files in the ``quests/`` directory.  When fulfilled
or expired they are moved to ``quests/completed/`` or ``quests/expired/``.
"""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

import yaml

from .config import _normalize_time, _parse_enabled_flag
from .catalogs import load_catalogs, merge_restaurant_ref

logger = logging.getLogger(__name__)

QUESTS_DIR = Path("quests")
COMPLETED_DIR = QUESTS_DIR / "completed"
EXPIRED_DIR = QUESTS_DIR / "expired"

# Reserved template quest file that should never be treated as a real quest.
# This file is kept in-repo to help users format their own quests.
EXAMPLE_QUEST_STEM = "example-quest"


def is_ignored_quest_path(path: Path) -> bool:
    """Return True if *path* is a quest YAML file we should ignore.

    We intentionally ignore `quests/example-quest.yaml` because it's a
    template/example file, not a real quest to execute.
    """
    return path.stem == EXAMPLE_QUEST_STEM


# ── Data model ────────────────────────────────────────────────────────


@dataclass
class QuestRestaurant:
    """A restaurant in a quest's preference-ordered list."""

    name: str
    url: str
    seating_preference: str = ""  # e.g. "Bar Seating", "Patio"


@dataclass
class Quest:
    """A one-off booking request loaded from a YAML file."""

    id: str  # filename stem, e.g. "weekend-dinner"
    description: str
    party_size: int
    restaurants: list[QuestRestaurant]
    dates: list[date]
    time_range_start: str  # 24h "HH:MM"
    time_range_end: str  # 24h "HH:MM"
    poll_interval_minutes: int = 30
    expires: Optional[date] = None
    notify: bool = True
    source_path: Optional[Path] = None

    def is_expired(self) -> bool:
        """Check if this quest has expired (past expiry or all dates past)."""
        if self.expires and date.today() > self.expires:
            return True
        if all(d < date.today() for d in self.dates):
            return True
        return False

    def active_dates(self) -> list[date]:
        """Return dates that haven't passed yet, sorted."""
        today = date.today()
        return sorted(d for d in self.dates if d >= today)

    def time_preferences(self) -> list[str]:
        """Generate 15-minute slot times within the configured time range.

        E.g. range 17:00–20:00 → ["17:00","17:15","17:30","17:45","18:00",…,"20:00"]

        OpenTable uses 15-minute intervals for availability slots.
        """
        start_h, start_m = map(int, self.time_range_start.split(":"))
        end_h, end_m = map(int, self.time_range_end.split(":"))

        current_min = start_h * 60 + start_m
        end_min = end_h * 60 + end_m

        slots: list[str] = []
        while current_min <= end_min:
            h, m = divmod(current_min, 60)
            slots.append(f"{h:02d}:{m:02d}")
            current_min += 15

        return slots


# ── YAML parsing helpers ──────────────────────────────────────────────


def _parse_time_range(raw: list[str]) -> tuple[str, str]:
    """Parse ``["5:00 PM", "8:00 PM"]`` → ``("17:00", "20:00")``."""
    if len(raw) != 2:
        raise ValueError(f"time_range must have exactly 2 entries, got {len(raw)}")
    return _normalize_time(raw[0]), _normalize_time(raw[1])


def _parse_dates(raw: list) -> list[date]:
    """Parse quest date entries and expand ranges.

    Supported entries (repeatable):
      - Single ISO date string (YYYY-MM-DD)
      - ``datetime.date`` / ``datetime.datetime``
      - Inclusive range as mapping: ``{start: YYYY-MM-DD, end: YYYY-MM-DD}``
      - Inclusive range as 2-item list: ``[YYYY-MM-DD, YYYY-MM-DD]``
    """

    def _coerce_date(value: object) -> date:
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        if isinstance(value, str):
            return date.fromisoformat(value)
        raise ValueError(f"Unsupported date entry: {value!r}")

    out: set[date] = set()

    for entry in raw:
        if isinstance(entry, (date, datetime, str)):
            out.add(_coerce_date(entry))
            continue

        if isinstance(entry, dict):
            if "start" not in entry or "end" not in entry:
                raise ValueError(
                    f"Date range mapping must include start/end, got: {entry!r}"
                )
            start = _coerce_date(entry["start"])
            end = _coerce_date(entry["end"])
            if start > end:
                raise ValueError(f"Date range start > end: {start} > {end}")
            cur = start
            while cur <= end:
                out.add(cur)
                cur = cur + timedelta(days=1)
            continue

        if isinstance(entry, (list, tuple)) and len(entry) == 2:
            start = _coerce_date(entry[0])
            end = _coerce_date(entry[1])
            if start > end:
                raise ValueError(f"Date range start > end: {start} > {end}")
            cur = start
            while cur <= end:
                out.add(cur)
                cur = cur + timedelta(days=1)
            continue

        raise ValueError(f"Unsupported date entry: {entry!r}")

    return sorted(out)


# ── File loading ──────────────────────────────────────────────────────


def load_quest_from_file(path: Path) -> Quest:
    """Load a Quest from a YAML file."""
    with open(path) as f:
        raw = yaml.safe_load(f)

    quest_id = path.stem

    catalogs = load_catalogs()
    restaurants: list[QuestRestaurant] = []
    for r in raw.get("restaurants", []) or []:
        if not isinstance(r, dict):
            raise ValueError(f"Quest restaurant entry must be a mapping, got: {r!r}")
        expanded = merge_restaurant_ref(r, catalogs)
        restaurants.append(
            QuestRestaurant(
                name=expanded["name"],
                url=expanded["url"],
                seating_preference=expanded.get("seating_preference", ""),
            )
        )

    dates = _parse_dates(raw.get("dates", []))
    start, end = _parse_time_range(raw.get("time_range", ["5:00 PM", "9:00 PM"]))

    expires_raw = raw.get("expires")
    if isinstance(expires_raw, datetime):
        expires: Optional[date] = expires_raw.date()
    elif isinstance(expires_raw, date):
        expires = expires_raw
    elif isinstance(expires_raw, str):
        expires = date.fromisoformat(expires_raw)
    else:
        expires = None

    quest = Quest(
        id=quest_id,
        description=raw.get("description", ""),
        party_size=raw.get("party_size", 2),
        restaurants=restaurants,
        dates=dates,
        time_range_start=start,
        time_range_end=end,
        poll_interval_minutes=raw.get("poll_interval_minutes", 30),
        expires=expires,
        notify=raw.get("notify", True),
        source_path=path,
    )

    logger.info(
        "Loaded quest %r: %s — %d restaurant(s), %d date(s), %s–%s, poll every %d min",
        quest.id,
        quest.description,
        len(quest.restaurants),
        len(quest.dates),
        quest.time_range_start,
        quest.time_range_end,
        quest.poll_interval_minutes,
    )
    for r in quest.restaurants:
        logger.info("    • %s: %s", r.name, r.url)
    for d in quest.dates:
        logger.info("    • %s (%s)", d, d.strftime("%A"))

    return quest


def discover_quests(quests_dir: Path = QUESTS_DIR) -> list[Quest]:
    """Scan the quests directory for YAML files and load them."""
    if not quests_dir.exists():
        logger.debug("Quests directory does not exist: %s", quests_dir)
        return []

    paths = sorted(quests_dir.glob("*.yaml")) + sorted(quests_dir.glob("*.yml"))
    quests: list[Quest] = []

    for path in paths:
        if is_ignored_quest_path(path):
            logger.debug("Ignoring quest template file: %s", path)
            continue
        try:
            with open(path) as f:
                raw = yaml.safe_load(f) or {}
            if isinstance(raw, dict) and not _parse_enabled_flag(
                raw.get("enabled", True),
                context=f"{path.name}",
            ):
                logger.info("Skipping disabled quest file: %s", path)
                continue
            quests.append(load_quest_from_file(path))
        except Exception:
            logger.exception("Failed to load quest from %s — skipping", path)

    if quests:
        logger.info("Discovered %d active quest(s) in %s", len(quests), quests_dir)
    else:
        logger.debug("No quest files found in %s", quests_dir)

    return quests


# ── File lifecycle management ─────────────────────────────────────────


def move_quest_file(quest: Quest, destination: str) -> None:
    """Move a quest YAML file to ``completed/`` or ``expired/`` subdirectory."""
    if not quest.source_path or not quest.source_path.exists():
        logger.warning("Quest %r has no source file to move", quest.id)
        return

    if destination == "completed":
        dest_dir = COMPLETED_DIR
    elif destination == "expired":
        dest_dir = EXPIRED_DIR
    else:
        raise ValueError(f"Unknown destination: {destination}")

    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / quest.source_path.name
    shutil.move(str(quest.source_path), str(dest))
    logger.info("Moved quest file %s → %s", quest.source_path, dest)
