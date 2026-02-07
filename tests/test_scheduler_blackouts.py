import unittest
from datetime import datetime
from unittest.mock import patch

from src.config import AppConfig, BlackoutConfig, RestaurantConfig
from src.scheduler import CST, plan_jobs


class TestSchedulerBlackouts(unittest.TestCase):
    def test_plan_jobs_skips_blacked_out_targets(self) -> None:
        # Fixed "now" so plan_jobs() is deterministic.
        fixed_now = datetime(2026, 2, 5, 12, 0, 0, tzinfo=CST)  # Thu

        # compute_next_midnight(after=fixed_now) => Fri 2026-02-06 00:00 CST
        # target_date with advance_days=0 => 2026-02-06 (Friday)
        rest = RestaurantConfig(
            name="Test Restaurant",
            url="https://example.com",
            advance_days=0,
            day_preferences=["friday"],
            time_preferences=["5:30 PM"],
        )

        cfg_no_blackout = AppConfig(restaurants=[rest], blackouts=BlackoutConfig())

        with patch("src.scheduler.now_cst", return_value=fixed_now):
            jobs = plan_jobs(cfg_no_blackout, horizon_days=1)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].target_date.isoformat(), "2026-02-06")

        cfg_blackout = AppConfig(
            restaurants=[rest],
            blackouts=BlackoutConfig.from_raw(["2026-02-06"]),
        )
        with patch("src.scheduler.now_cst", return_value=fixed_now):
            jobs2 = plan_jobs(cfg_blackout, horizon_days=1)
        self.assertEqual(jobs2, [])

