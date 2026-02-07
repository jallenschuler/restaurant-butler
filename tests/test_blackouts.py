import unittest
from datetime import date, datetime

from src.config import BlackoutConfig


class TestBlackoutConfig(unittest.TestCase):
    def test_from_raw_accepts_dates_and_ranges(self) -> None:
        cfg = BlackoutConfig.from_raw(
            [
                "2026-03-08",
                date(2026, 3, 9),
                datetime(2026, 3, 10, 12, 0, 0),
                {"start": "2026-03-11", "end": "2026-03-14"},
                ["2026-03-20", "2026-03-21"],
            ]
        )

        self.assertTrue(cfg.is_blackout(date(2026, 3, 8)))
        self.assertTrue(cfg.is_blackout(date(2026, 3, 9)))
        self.assertTrue(cfg.is_blackout(date(2026, 3, 10)))
        self.assertTrue(cfg.is_blackout(date(2026, 3, 11)))
        self.assertTrue(cfg.is_blackout(date(2026, 3, 14)))
        self.assertTrue(cfg.is_blackout(date(2026, 3, 20)))
        self.assertTrue(cfg.is_blackout(date(2026, 3, 21)))

        self.assertFalse(cfg.is_blackout(date(2026, 3, 7)))
        self.assertFalse(cfg.is_blackout(date(2026, 3, 15)))
        self.assertFalse(cfg.is_blackout(date(2026, 3, 22)))

    def test_from_raw_rejects_invalid_range(self) -> None:
        with self.assertRaises(ValueError):
            BlackoutConfig.from_raw([{"start": "2026-03-14", "end": "2026-03-11"}])

