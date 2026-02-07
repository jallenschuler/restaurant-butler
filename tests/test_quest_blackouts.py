import unittest
from datetime import date
from unittest.mock import MagicMock

from src.config import BlackoutConfig
from src.quest import Quest, QuestRestaurant
from src.quest_scanner import scan_and_book_quest


class TestQuestBlackouts(unittest.IsolatedAsyncioTestCase):
    async def test_quest_dates_filtered_by_blackouts(self) -> None:
        quest = Quest(
            id="q1",
            description="test",
            party_size=2,
            restaurants=[
                QuestRestaurant(name="Rolf & Daughters", url="https://example.com")
            ],
            dates=[date(2026, 3, 20)],
            time_range_start="17:00",
            time_range_end="20:00",
            poll_interval_minutes=30,
            expires=None,
            notify=True,
            source_path=None,
        )

        page = MagicMock()
        blackouts = BlackoutConfig.from_raw([{"start": "2026-03-08", "end": "2026-03-25"}])

        result = await scan_and_book_quest(page, quest, blackouts=blackouts)
        self.assertFalse(result.found)
        self.assertEqual(result.checks_performed, 0)
        self.assertIn("blacked out", (result.error or "").lower())

