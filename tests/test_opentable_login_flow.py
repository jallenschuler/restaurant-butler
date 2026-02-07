import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from src.config import OpenTableCredentials
from src.opentable import auth


class TestOpenTableLoginFlow(unittest.IsolatedAsyncioTestCase):
    async def test_login_happy_path_runs_full_flow(self) -> None:
        credentials = OpenTableCredentials(
            email="user@example.com",
            imap_host="imap.gmail.com",
            imap_user="smtp-inbox@example.com",
            imap_password="app-password",
        )

        # Minimal Page stub (we mock everything else at the auth module boundary)
        page = MagicMock()
        page.url = auth.AUTH_START_URL
        page.wait_for_timeout = AsyncMock()

        # OTP input locator stub (auth.login waits for it to become visible)
        otp_locator = MagicMock()
        otp_locator.first.wait_for = AsyncMock()
        page.locator.return_value = otp_locator

        with (
            patch.object(auth, "clear_existing_otp_emails") as clear_mock,
            patch.object(auth, "fetch_otp_from_email", return_value="123456") as fetch_mock,
            patch.object(auth, "navigate_with_retry", new_callable=AsyncMock) as nav_mock,
            patch.object(auth, "_switch_to_email_login", new_callable=AsyncMock) as switch_mock,
            patch.object(auth, "_fill_email", new_callable=AsyncMock, return_value=True) as fill_mock,
            patch.object(auth, "_submit_form", new_callable=AsyncMock) as submit_mock,
            patch.object(auth, "_enter_otp", new_callable=AsyncMock, return_value=True) as enter_mock,
            patch.object(auth, "_submit_otp_if_needed", new_callable=AsyncMock) as submit_otp_mock,
            patch.object(auth, "_verify_login_success", new_callable=AsyncMock, return_value=True) as verify_mock,
        ):
            ok = await auth.login(page, credentials)

        self.assertTrue(ok)

        clear_mock.assert_called_once_with(
            "imap.gmail.com", "smtp-inbox@example.com", "app-password"
        )
        nav_mock.assert_awaited_once_with(page, auth.AUTH_START_URL)
        switch_mock.assert_awaited_once_with(page)
        fill_mock.assert_awaited_once_with(page, "user@example.com")
        submit_mock.assert_awaited_once_with(page)

        otp_locator.first.wait_for.assert_awaited_once_with(
            state="visible", timeout=15_000
        )

        fetch_mock.assert_called_once_with(
            "imap.gmail.com", "smtp-inbox@example.com", "app-password"
        )
        enter_mock.assert_awaited_once_with(page, "123456")
        submit_otp_mock.assert_awaited_once_with(page)
        verify_mock.assert_awaited_once_with(page)

