import tempfile
import unittest
from pathlib import Path

from src.quest import load_quest_from_file


class TestQuestDateRanges(unittest.TestCase):
    def test_load_quest_expands_date_ranges(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            quest_path = Path(td) / "range-quest.yaml"
            quest_path.write_text(
                "\n".join(
                    [
                        'description: "test"',
                        "party_size: 2",
                        "restaurants:",
                        '  - name: "Test"',
                        '    url: "https://example.com"',
                        "dates:",
                        "  - start: 2026-03-01",
                        "    end: 2026-03-03",
                        "  - 2026-03-10",
                        "  - [2026-03-20, 2026-03-21]",
                        'time_range: ["5:00 PM", "8:00 PM"]',
                        "poll_interval_minutes: 15",
                        "notify: true",
                        "",
                    ]
                )
            )

            q = load_quest_from_file(quest_path)

        got = [d.isoformat() for d in q.dates]
        self.assertEqual(
            got,
            [
                "2026-03-01",
                "2026-03-02",
                "2026-03-03",
                "2026-03-10",
                "2026-03-20",
                "2026-03-21",
            ],
        )

