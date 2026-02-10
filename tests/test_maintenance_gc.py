import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from src.config import RetentionConfig
from src.maintenance import prune_files
from src.state import StateDB


class TestRetentionConfig(unittest.TestCase):
    def test_retention_defaults(self) -> None:
        r = RetentionConfig.from_raw(None)
        self.assertEqual(r.screenshots_keep_days, 7)
        self.assertEqual(r.screenshots_keep_last, 500)
        self.assertEqual(r.logs_keep_days, 30)
        self.assertEqual(r.db_attempts_keep_days, 180)
        self.assertEqual(r.db_quest_checks_keep_days, 180)

    def test_retention_parses_nested(self) -> None:
        r = RetentionConfig.from_raw(
            {
                "screenshots": {"keep_days": 3, "keep_last": 10},
                "logs": {"keep_days": 14, "keep_last": 20},
                "db": {"attempts_keep_days": 90, "quest_checks_keep_days": 120},
                "quests": {"completed_keep_days": 30, "expired_keep_days": 60},
            }
        )
        self.assertEqual(r.screenshots_keep_days, 3)
        self.assertEqual(r.screenshots_keep_last, 10)
        self.assertEqual(r.logs_keep_days, 14)
        self.assertEqual(r.logs_keep_last, 20)
        self.assertEqual(r.db_attempts_keep_days, 90)
        self.assertEqual(r.db_quest_checks_keep_days, 120)
        self.assertEqual(r.quests_completed_keep_days, 30)
        self.assertEqual(r.quests_expired_keep_days, 60)


class TestPruneFiles(unittest.TestCase):
    def test_prune_by_age(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            old = d / "old.png"
            new = d / "new.png"
            old.write_bytes(b"x" * 10)
            new.write_bytes(b"x" * 10)

            old_ts = (datetime.now() - timedelta(days=10)).timestamp()
            os.utime(old, (old_ts, old_ts))

            res = prune_files(d, patterns=("*.png",), keep_days=7, keep_last=None)
            self.assertEqual(res.deleted_files, 1)
            self.assertFalse(old.exists())
            self.assertTrue(new.exists())

    def test_prune_by_count(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            files = []
            for i in range(3):
                p = d / f"f{i}.png"
                p.write_bytes(b"x" * 10)
                files.append(p)

            res = prune_files(d, patterns=("*.png",), keep_days=None, keep_last=1)
            self.assertEqual(res.deleted_files, 2)
            remaining = list(d.glob("*.png"))
            self.assertEqual(len(remaining), 1)


class TestDBPrune(unittest.TestCase):
    def test_prune_attempts_and_quest_checks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "butler.db"
            db = StateDB(db_path)
            db.connect()
            try:
                old = (datetime.now() - timedelta(days=400)).isoformat()
                new = datetime.now().isoformat()

                db.conn.execute(
                    "INSERT INTO attempts (restaurant, target_date, target_time, result, error_message, attempted_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    ("X", "2026-01-01", "18:00", "error", None, old),
                )
                db.conn.execute(
                    "INSERT INTO attempts (restaurant, target_date, target_time, result, error_message, attempted_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    ("X", "2026-01-02", "18:00", "error", None, new),
                )

                db.conn.execute(
                    "INSERT INTO quest_checks (quest_id, restaurant, target_date, result, booked_time, error_message, checked_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    ("q", "X", "2026-01-01", "no_availability", None, None, old),
                )
                db.conn.execute(
                    "INSERT INTO quest_checks (quest_id, restaurant, target_date, result, booked_time, error_message, checked_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    ("q", "X", "2026-01-02", "no_availability", None, None, new),
                )
                db.conn.commit()

                self.assertEqual(db.prune_attempts(keep_days=180), 1)
                self.assertEqual(db.prune_quest_checks(keep_days=180), 1)

                attempts = db.conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0]
                checks = db.conn.execute("SELECT COUNT(*) FROM quest_checks").fetchone()[0]
                self.assertEqual(attempts, 1)
                self.assertEqual(checks, 1)
            finally:
                db.close()

