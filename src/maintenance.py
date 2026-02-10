"""Maintenance / garbage collection.

This daemon generates debug artifacts (screenshots, logs) and keeps historical
rows (attempts, quest checks) in SQLite. Without pruning, these can grow
unbounded and eventually fill the disk.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable, Optional

from .config import AppConfig
from .state import StateDB

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PruneResult:
    deleted_files: int = 0
    freed_bytes: int = 0


def _iter_files(dir_path: Path, patterns: Iterable[str]) -> list[Path]:
    files: list[Path] = []
    for pat in patterns:
        files.extend(dir_path.glob(pat))
    # sort newest-first
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return files


def prune_files(
    dir_path: Path,
    *,
    patterns: Iterable[str],
    keep_days: Optional[int],
    keep_last: Optional[int],
) -> PruneResult:
    """Prune files in *dir_path* by age and/or count.

    - If keep_days is None: age-based pruning is disabled.
    - If keep_last is None: count-based pruning is disabled.
    - If keep_days == 0: keep no files by age (i.e. delete everything older than now),
      but practically you should use None to disable age pruning.
    - If keep_last == 0: keep no files by count (i.e. delete all matching files),
      but practically you should use None to disable count pruning.
    """
    if not dir_path.exists():
        return PruneResult()

    if keep_days is not None and keep_days < 0:
        raise ValueError("keep_days must be >= 0 or None")
    if keep_last is not None and keep_last < 0:
        raise ValueError("keep_last must be >= 0 or None")

    cutoff_ts: Optional[float] = None
    if keep_days is not None:
        cutoff_ts = (datetime.now() - timedelta(days=keep_days)).timestamp()

    deleted = 0
    freed = 0

    files = _iter_files(dir_path, patterns)
    for idx, path in enumerate(files):
        try:
            st = path.stat()
        except FileNotFoundError:
            continue

        delete = False
        if keep_last is not None and idx >= keep_last:
            delete = True
        if cutoff_ts is not None and st.st_mtime < cutoff_ts:
            delete = True

        if not delete:
            continue

        try:
            size = st.st_size
            path.unlink(missing_ok=True)
            deleted += 1
            freed += size
        except Exception as e:
            logger.warning("Failed to delete %s: %s", path, e)

    return PruneResult(deleted_files=deleted, freed_bytes=freed)


def _fmt_bytes(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    for unit in ("KB", "MB", "GB", "TB"):
        n_f = n / 1024.0
        if n_f < 1024:
            return f"{n_f:.1f} {unit}"
        n = int(n_f)
    return f"{n} B"


def run_garbage_collection(config: AppConfig, db: StateDB) -> None:
    """Run garbage collection according to the configured retention policy."""
    r = config.retention

    # ── Screenshots ───────────────────────────────────────────────
    screenshots_dir = config.data_dir / "screenshots"
    res = prune_files(
        screenshots_dir,
        patterns=("*.png",),
        keep_days=r.screenshots_keep_days,
        keep_last=r.screenshots_keep_last,
    )
    if res.deleted_files:
        logger.info(
            "GC: pruned %d screenshot(s) from %s (freed %s)",
            res.deleted_files,
            screenshots_dir,
            _fmt_bytes(res.freed_bytes),
        )

    # ── Logs ─────────────────────────────────────────────────────
    logs_dir = config.log_dir
    res = prune_files(
        logs_dir,
        patterns=("butler-*.log",),
        keep_days=r.logs_keep_days,
        keep_last=r.logs_keep_last,
    )
    if res.deleted_files:
        logger.info(
            "GC: pruned %d log file(s) from %s (freed %s)",
            res.deleted_files,
            logs_dir,
            _fmt_bytes(res.freed_bytes),
        )

    # ── Quest archival YAML (optional) ────────────────────────────
    if r.quests_completed_keep_days is not None or r.quests_expired_keep_days is not None:
        completed_dir = Path("quests/completed")
        expired_dir = Path("quests/expired")

        if r.quests_completed_keep_days is not None:
            res = prune_files(
                completed_dir,
                patterns=("*.yaml", "*.yml"),
                keep_days=r.quests_completed_keep_days,
                keep_last=None,
            )
            if res.deleted_files:
                logger.info(
                    "GC: pruned %d completed quest file(s) (freed %s)",
                    res.deleted_files,
                    _fmt_bytes(res.freed_bytes),
                )

        if r.quests_expired_keep_days is not None:
            res = prune_files(
                expired_dir,
                patterns=("*.yaml", "*.yml"),
                keep_days=r.quests_expired_keep_days,
                keep_last=None,
            )
            if res.deleted_files:
                logger.info(
                    "GC: pruned %d expired quest file(s) (freed %s)",
                    res.deleted_files,
                    _fmt_bytes(res.freed_bytes),
                )

    # ── SQLite history ────────────────────────────────────────────
    if r.db_attempts_keep_days is not None:
        db.prune_attempts(r.db_attempts_keep_days)
    if r.db_quest_checks_keep_days is not None:
        db.prune_quest_checks(r.db_quest_checks_keep_days)

