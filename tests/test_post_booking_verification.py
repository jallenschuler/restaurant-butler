import unittest
from datetime import date
from unittest.mock import AsyncMock, patch

from src.opentable.reservations import OpenTableReservation, verify_upcoming_reservation


class TestPostBookingVerification(unittest.IsolatedAsyncioTestCase):
    async def test_verify_upcoming_reservation_finds_match(self) -> None:
        expected = OpenTableReservation(
            restaurant_name="Rolf and Daughters",
            booking_date=date(2026, 3, 20),
            booking_time="18:00",
            party_size=2,
            status="upcoming",
        )

        with patch(
            "src.opentable.reservations.fetch_upcoming_reservations",
            new=AsyncMock(return_value=[expected]),
        ):
            page = AsyncMock()
            found = await verify_upcoming_reservation(
                page,
                expected_restaurant="Rolf & Daughters",
                expected_date=date(2026, 3, 20),
                expected_time_24="18:00",
                expected_party_size=2,
                retries=1,
            )
            self.assertIsNotNone(found)
            assert found is not None
            self.assertEqual(found.booking_time, "18:00")

    async def test_verify_upcoming_reservation_retries_then_finds(self) -> None:
        expected = OpenTableReservation(
            restaurant_name="Kase x Noko",
            booking_date=date(2026, 2, 14),
            booking_time="17:45",
            party_size=2,
            status="upcoming",
        )

        fetch = AsyncMock(side_effect=[[], [expected]])

        with patch("src.opentable.reservations.fetch_upcoming_reservations", new=fetch):
            page = AsyncMock()
            found = await verify_upcoming_reservation(
                page,
                expected_restaurant="Kase x Noko",
                expected_date=date(2026, 2, 14),
                expected_time_24="17:45",
                expected_party_size=2,
                retries=2,
                delay_seconds=0,  # avoid waiting in tests
            )
            self.assertIsNotNone(found)
            self.assertEqual(fetch.await_count, 2)

    async def test_verify_upcoming_reservation_returns_none_on_mismatch(self) -> None:
        other = OpenTableReservation(
            restaurant_name="Blue Sushi Sake Grill - Fifth + Broadway",
            booking_date=date(2026, 2, 7),
            booking_time="17:45",
            party_size=2,
            status="upcoming",
        )

        with patch(
            "src.opentable.reservations.fetch_upcoming_reservations",
            new=AsyncMock(return_value=[other]),
        ):
            page = AsyncMock()
            found = await verify_upcoming_reservation(
                page,
                expected_restaurant="Kase x Noko",
                expected_date=date(2026, 2, 14),
                expected_time_24="17:45",
                expected_party_size=2,
                retries=1,
            )
            self.assertIsNone(found)

