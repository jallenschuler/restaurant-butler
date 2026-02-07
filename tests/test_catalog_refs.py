import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.catalogs import CatalogRegistry, CatalogRestaurant, merge_restaurant_ref
from src.config import load_config
from src.quest import load_quest_from_file


class TestCatalogRefs(unittest.TestCase):
    def _registry(self) -> CatalogRegistry:
        reg = CatalogRegistry()
        reg.add(
            CatalogRestaurant(
                catalog="testcity",
                id="rolf-and-daughters",
                name="Rolf & Daughters",
                url="https://example.com/rolf",
                default_seating_preference="Bar Seating",
            ),
            source="test",
        )
        return reg

    def test_merge_restaurant_ref_applies_catalog_defaults_and_overrides(self) -> None:
        reg = self._registry()

        merged = merge_restaurant_ref({"ref": "rolf-and-daughters"}, reg)
        self.assertEqual(merged["name"], "Rolf & Daughters")
        self.assertEqual(merged["url"], "https://example.com/rolf")
        self.assertEqual(merged["seating_preference"], "Bar Seating")

        merged2 = merge_restaurant_ref(
            {"ref": "rolf-and-daughters", "seating_preference": "Patio"},
            reg,
        )
        self.assertEqual(merged2["seating_preference"], "Patio")

    def test_load_quest_from_file_supports_restaurant_ref(self) -> None:
        reg = self._registry()
        with tempfile.TemporaryDirectory() as td:
            quest_path = Path(td) / "q.yaml"
            quest_path.write_text(
                "\n".join(
                    [
                        'description: "test"',
                        "party_size: 2",
                        "restaurants:",
                        '  - ref: "rolf-and-daughters"',
                        "dates:",
                        "  - 2026-03-20",
                        'time_range: ["5:00 PM", "8:00 PM"]',
                        "poll_interval_minutes: 30",
                        "notify: true",
                        "",
                    ]
                )
            )

            with patch("src.quest.load_catalogs", return_value=reg):
                q = load_quest_from_file(quest_path)

        self.assertEqual(len(q.restaurants), 1)
        self.assertEqual(q.restaurants[0].name, "Rolf & Daughters")
        self.assertEqual(q.restaurants[0].url, "https://example.com/rolf")
        self.assertEqual(q.restaurants[0].seating_preference, "Bar Seating")

    def test_load_config_supports_sniper_restaurant_ref(self) -> None:
        reg = self._registry()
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
                        "  - ref: rolf-and-daughters",
                        "    advance_days: 42",
                        "    day_preferences: [friday]",
                        "    time_preferences: [\"6:00 PM\"]",
                        "",
                    ]
                )
            )

            with patch("src.config.load_catalogs", return_value=reg), patch("src.config.load_dotenv"):
                c = load_config(config_path=str(cfg_dir))

        self.assertEqual(len(c.restaurants), 1)
        self.assertEqual(c.restaurants[0].name, "Rolf & Daughters")
        self.assertEqual(c.restaurants[0].url, "https://example.com/rolf")

