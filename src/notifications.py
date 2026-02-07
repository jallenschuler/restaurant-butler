"""Email notifications for booking results."""

from __future__ import annotations

import logging
import smtplib
from datetime import date
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Optional

from .config import EmailConfig

logger = logging.getLogger(__name__)


class EmailNotifier:
    """Sends booking notification emails via SMTP."""

    def __init__(self, config: EmailConfig) -> None:
        self.config = config

    def _send(self, subject: str, body_html: str, body_text: str) -> None:
        """Send an email using the configured SMTP settings."""
        if not self.config.enabled:
            logger.debug("Email notifications disabled — skipping send")
            return

        if not all([self.config.SMTP_EMAIL, self.config.smtp_password, self.config.recipient]):
            logger.warning(
                "Email config incomplete (user=%s, recipient=%s) — skipping",
                bool(self.config.SMTP_EMAIL),
                bool(self.config.recipient),
            )
            return

        logger.info(
            "Sending email: subject=%r, to=%s, via=%s:%d",
            subject, self.config.recipient, self.config.smtp_host, self.config.smtp_port,
        )

        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = self.config.SMTP_EMAIL
        msg["To"] = self.config.recipient

        msg.attach(MIMEText(body_text, "plain"))
        msg.attach(MIMEText(body_html, "html"))

        try:
            with smtplib.SMTP(self.config.smtp_host, self.config.smtp_port) as server:
                server.ehlo()
                server.starttls()
                server.ehlo()
                server.login(self.config.SMTP_EMAIL, self.config.smtp_password)
                server.sendmail(self.config.SMTP_EMAIL, self.config.recipient, msg.as_string())
            logger.info("✉️  Email sent successfully to %s", self.config.recipient)
        except Exception:
            logger.exception("Failed to send notification email to %s", self.config.recipient)

    def notify_booking_success(
        self,
        restaurant: str,
        booking_date: date,
        booking_time: str,
        party_size: int,
        confirmation_id: Optional[str] = None,
    ) -> None:
        """Send a success notification for a completed booking."""
        date_str = booking_date.strftime("%A, %B %d, %Y")
        subject = f"Booking Confirmed: {restaurant} on {date_str}"

        conf_line = ""
        if confirmation_id:
            conf_line = f"<p><strong>Confirmation:</strong> {confirmation_id}</p>"

        body_html = f"""
        <div style="font-family: sans-serif; max-width: 500px;">
            <h2 style="color: #2d8659;">Reservation Booked</h2>
            <p><strong>Restaurant:</strong> {restaurant}</p>
            <p><strong>Date:</strong> {date_str}</p>
            <p><strong>Time:</strong> {booking_time}</p>
            <p><strong>Party size:</strong> {party_size}</p>
            {conf_line}
            <hr>
            <p style="color: #888; font-size: 12px;">
                Booked automatically by Restaurant butler.
            </p>
        </div>
        """

        body_text = (
            f"Reservation Booked\n\n"
            f"Restaurant: {restaurant}\n"
            f"Date: {date_str}\n"
            f"Time: {booking_time}\n"
            f"Party size: {party_size}\n"
        )
        if confirmation_id:
            body_text += f"Confirmation: {confirmation_id}\n"

        self._send(subject, body_html, body_text)

    def notify_booking_failure(
        self,
        restaurant: str,
        booking_date: date,
        reason: str,
        screenshot_path: Optional[str] = None,
    ) -> None:
        """Send a failure notification when booking could not be completed."""
        date_str = booking_date.strftime("%A, %B %d, %Y")
        subject = f"Booking Failed: {restaurant} on {date_str}"

        debug_line_html = ""
        debug_line_text = ""
        if screenshot_path:
            debug_line_html = f"<p><strong>Debug screenshot:</strong> <code>{screenshot_path}</code></p>"
            debug_line_text = f"Debug screenshot: {screenshot_path}\n"

        body_html = f"""
        <div style="font-family: sans-serif; max-width: 500px;">
            <h2 style="color: #cc3333;">Booking Failed</h2>
            <p><strong>Restaurant:</strong> {restaurant}</p>
            <p><strong>Date:</strong> {date_str}</p>
            <p><strong>Reason:</strong> {reason}</p>
            {debug_line_html}
            <hr>
            <p style="color: #888; font-size: 12px;">
                Restaurant butler will try again on the next eligible night.
            </p>
        </div>
        """

        body_text = (
            f"Booking Failed\n\n"
            f"Restaurant: {restaurant}\n"
            f"Date: {date_str}\n"
            f"Reason: {reason}\n"
            f"{debug_line_text}"
        )

        self._send(subject, body_html, body_text)

    def notify_skipped(
        self,
        restaurant: str,
        booking_date: date,
        reason: str,
    ) -> None:
        """Send a notification when a booking attempt was skipped."""
        date_str = booking_date.strftime("%A, %B %d, %Y")
        subject = f"Booking Skipped: {restaurant} ({date_str})"

        body_html = f"""
        <div style="font-family: sans-serif; max-width: 500px;">
            <h2 style="color: #cc9900;">Booking Skipped</h2>
            <p><strong>Restaurant:</strong> {restaurant}</p>
            <p><strong>Target date:</strong> {date_str}</p>
            <p><strong>Reason:</strong> {reason}</p>
            <hr>
            <p style="color: #888; font-size: 12px;">
                Restaurant butler — no action taken.
            </p>
        </div>
        """

        body_text = (
            f"Booking Skipped\n\n"
            f"Restaurant: {restaurant}\n"
            f"Target date: {date_str}\n"
            f"Reason: {reason}\n"
        )

        self._send(subject, body_html, body_text)

    # ── Quest notifications ───────────────────────────────────────────

    def notify_quest_fulfilled(
        self,
        quest_id: str,
        quest_description: str,
        restaurant: str,
        booking_date: date,
        booking_time: str,
        party_size: int,
        confirmation_id: Optional[str] = None,
        checks_performed: int = 0,
    ) -> None:
        """Send a notification when a quest is fulfilled (reservation booked)."""
        date_str = booking_date.strftime("%A, %B %d, %Y")
        subject = f"🎯 Quest Fulfilled: {restaurant} on {date_str}"

        conf_line = ""
        if confirmation_id:
            conf_line = f"<p><strong>Confirmation:</strong> {confirmation_id}</p>"

        body_html = f"""
        <div style="font-family: sans-serif; max-width: 500px;">
            <h2 style="color: #2d8659;">🎯 Quest Fulfilled!</h2>
            <p style="color: #555; font-style: italic;">"{quest_description}"</p>
            <p><strong>Restaurant:</strong> {restaurant}</p>
            <p><strong>Date:</strong> {date_str}</p>
            <p><strong>Time:</strong> {booking_time}</p>
            <p><strong>Party size:</strong> {party_size}</p>
            {conf_line}
            <p><strong>Checks performed:</strong> {checks_performed}</p>
            <hr>
            <p style="color: #888; font-size: 12px;">
                Quest "{quest_id}" has been completed and archived.
                Booked automatically by Restaurant butler.
            </p>
        </div>
        """

        body_text = (
            f"Quest Fulfilled!\n\n"
            f"Quest: {quest_description}\n"
            f"Restaurant: {restaurant}\n"
            f"Date: {date_str}\n"
            f"Time: {booking_time}\n"
            f"Party size: {party_size}\n"
        )
        if confirmation_id:
            body_text += f"Confirmation: {confirmation_id}\n"
        body_text += f"Checks performed: {checks_performed}\n"

        logger.info(
            "Sending quest-fulfilled notification: quest=%s, restaurant=%s, date=%s",
            quest_id, restaurant, date_str,
        )
        self._send(subject, body_html, body_text)

    def notify_quest_booking_failure(
        self,
        quest_id: str,
        quest_description: str,
        restaurant: str,
        booking_date: date,
        booking_time: str,
        party_size: int,
        reason: str,
        screenshot_path: Optional[str] = None,
    ) -> None:
        """Send a notification when a quest found availability but did not book."""
        date_str = booking_date.strftime("%A, %B %d, %Y")
        subject = f"❌ Quest Booking Failed: {restaurant} on {date_str}"

        debug_line_html = ""
        debug_line_text = ""
        if screenshot_path:
            debug_line_html = f"<p><strong>Debug screenshot:</strong> <code>{screenshot_path}</code></p>"
            debug_line_text = f"Debug screenshot: {screenshot_path}\n"

        body_html = f"""
        <div style="font-family: sans-serif; max-width: 500px;">
            <h2 style="color: #cc3333;">❌ Quest Booking Failed</h2>
            <p style="color: #555; font-style: italic;">"{quest_description}"</p>
            <p><strong>Quest ID:</strong> {quest_id}</p>
            <p><strong>Restaurant:</strong> {restaurant}</p>
            <p><strong>Date:</strong> {date_str}</p>
            <p><strong>Time:</strong> {booking_time}</p>
            <p><strong>Party size:</strong> {party_size}</p>
            <p><strong>Reason:</strong> {reason}</p>
            {debug_line_html}
            <hr>
            <p style="color: #888; font-size: 12px;">
                Restaurant butler did not mark this quest fulfilled. It will keep polling.
            </p>
        </div>
        """

        body_text = (
            f"Quest Booking Failed\n\n"
            f"Quest: {quest_description}\n"
            f"Quest ID: {quest_id}\n"
            f"Restaurant: {restaurant}\n"
            f"Date: {date_str}\n"
            f"Time: {booking_time}\n"
            f"Party size: {party_size}\n"
            f"Reason: {reason}\n"
            f"{debug_line_text}"
        )

        logger.info(
            "Sending quest-booking-failure notification: quest=%s, restaurant=%s, date=%s",
            quest_id, restaurant, date_str,
        )
        self._send(subject, body_html, body_text)

    def notify_quest_expired(
        self,
        quest_id: str,
        quest_description: str,
        checks_performed: int = 0,
    ) -> None:
        """Send a notification when a quest expires without being fulfilled."""
        subject = f"⏰ Quest Expired: {quest_id}"

        body_html = f"""
        <div style="font-family: sans-serif; max-width: 500px;">
            <h2 style="color: #cc9900;">⏰ Quest Expired</h2>
            <p style="color: #555; font-style: italic;">"{quest_description}"</p>
            <p><strong>Quest ID:</strong> {quest_id}</p>
            <p><strong>Total checks performed:</strong> {checks_performed}</p>
            <p>All target dates have passed or the quest's expiry date was
            reached without finding availability.</p>
            <hr>
            <p style="color: #888; font-size: 12px;">
                Quest has been archived. Create a new quest to try again.
            </p>
        </div>
        """

        body_text = (
            f"Quest Expired\n\n"
            f"Quest: {quest_description}\n"
            f"Quest ID: {quest_id}\n"
            f"Checks performed: {checks_performed}\n"
            f"All target dates passed or expiry date reached.\n"
        )

        logger.info(
            "Sending quest-expired notification: quest=%s, checks=%d",
            quest_id, checks_performed,
        )
        self._send(subject, body_html, body_text)
