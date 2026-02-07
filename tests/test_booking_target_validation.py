import unittest

from src.opentable.booking import _parse_booking_summary_from_text, _names_match


class TestBookingTargetValidationParsing(unittest.TestCase):
    def test_parse_booking_summary_from_text_blue_sushi(self) -> None:
        text = "\n".join(
            [
                "You’re almost done!",
                "Blue Sushi Sake Grill - Fifth + Broadway",
                "Sat, Feb 7",
                "5:45 PM",
                "2 people (Standard • Main dining)",
            ]
        )
        s = _parse_booking_summary_from_text(text)
        self.assertIsNotNone(s)
        assert s is not None
        self.assertEqual(s.restaurant, "Blue Sushi Sake Grill - Fifth + Broadway")
        self.assertEqual((s.month, s.day), (2, 7))
        self.assertEqual(s.time_24, "17:45")
        self.assertEqual(s.party_size, 2)

    def test_names_match_ampersand_and_and(self) -> None:
        self.assertTrue(_names_match("Rolf & Daughters", "Rolf and Daughters"))
        self.assertTrue(_names_match("Kase x Noko", "Kase x Noko"))
        self.assertFalse(_names_match("Kase x Noko", "Blue Sushi Sake Grill"))

