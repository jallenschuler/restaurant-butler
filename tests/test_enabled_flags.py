import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.config import load_config
from src.quest import discover_quests


class TestEnabledFlags(unittest.TestCase):
    def test_load_config_skips_disabled_sniper_entries_before_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_dir = Path(td)
            (cfg_dir / "global.yaml").write_text(
                "\n".join(
                    [
                        "notifications:",
                        "  email:",
                        "    enabled: false",
                        "",
                    ]
                )
            )
            (cfg_dir / "sniper.yaml").write_text(
                "\n".join(
                    [
                        "restaurants:",
                        "  - enabled: false",
                        "    ref: missing-catalog-entry",
                        "    time_preferences: [\"6:00 PM\"]",
                        "  - name: Active Spot",
                        "    url: https://example.com/active",
                        "    time_preferences: [\"7:00 PM\"]",
                        "",
                    ]
                )
            )

            with patch("src.config.load_dotenv"):
                cfg = load_config(config_path=str(cfg_dir))

        self.assertEqual(len(cfg.restaurants), 1)
        self.assertEqual(cfg.restaurants[0].name, "Active Spot")
        self.assertEqual(cfg.restaurants[0].url, "https://example.com/active")

    def test_discover_quests_skips_disabled_files_before_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            quests_dir = Path(td)
            (quests_dir / "active.yaml").write_text(
                "\n".join(
                    [
                        'description: "active quest"',
                        "party_size: 2",
                        "restaurants:",
                        '  - name: "Test"',
                        '    url: "https://example.com/test"',
                        "dates:",
                        "  - 2026-04-09",
                        'time_range: ["5:00 PM", "8:00 PM"]',
                        "poll_interval_minutes: 15",
                        "notify: true",
                        "",
                    ]
                )
            )
            (quests_dir / "disabled.yaml").write_text(
                "\n".join(
                    [
                        "enabled: false",
                        'description: "disabled quest"',
                        'time_range: ["5:00 PM", "5:15 PM", "5:30 PM"]',
                        "",
                    ]
                )
            )

            quests = discover_quests(quests_dir)

        self.assertEqual(len(quests), 1)
        self.assertEqual(quests[0].id, "active")
