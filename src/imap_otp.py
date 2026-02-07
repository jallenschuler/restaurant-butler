"""Retrieve OpenTable OTP verification codes from email via IMAP.

The workflow is:
1. Before triggering the OTP, call `clear_existing_otp_emails` to mark
   any existing OpenTable messages as read.
2. Trigger the OTP on the website (handled by auth.py).
3. Call `fetch_otp_from_email` which polls for *unseen* OpenTable
   emails and extracts the verification code.
"""

from __future__ import annotations

import email
import imaplib
import logging
import re
import time
from email.header import decode_header
from typing import Optional

logger = logging.getLogger(__name__)

# Timing constants
OTP_WAIT_TIMEOUT = 90  # seconds
OTP_POLL_INTERVAL = 5  # seconds


# ── Public API ────────────────────────────────────────────────────────


def clear_existing_otp_emails(
    imap_host: str,
    imap_user: str,
    imap_password: str,
) -> None:
    """Mark all *unseen* OpenTable emails as read.

    Call this BEFORE triggering a new OTP so that `fetch_otp_from_email`
    only picks up the freshly sent code.
    """
    logger.info("Clearing existing unseen OpenTable emails (marking as read)")
    logger.debug("  IMAP host: %s, user: %s", imap_host, imap_user)
    try:
        conn = imaplib.IMAP4_SSL(imap_host, 993)
        try:
            conn.login(imap_user, imap_password)
            logger.debug("  IMAP login successful")
            conn.select("INBOX")

            _, data = conn.search(None, '(UNSEEN FROM "opentable")')
            if data and data[0]:
                msg_ids = data[0].split()
                for msg_id in msg_ids:
                    conn.store(msg_id, "+FLAGS", "\\Seen")
                logger.info(
                    "Marked %d existing OpenTable email(s) as read",
                    len(msg_ids),
                )
            else:
                logger.info("No unseen OpenTable emails to clear — inbox is clean")
        finally:
            try:
                conn.logout()
            except Exception:
                pass
    except Exception:
        logger.exception("Failed to clear existing OTP emails (non-fatal)")


def fetch_otp_from_email(
    imap_host: str,
    imap_user: str,
    imap_password: str,
    *,
    timeout: int = OTP_WAIT_TIMEOUT,
    poll_interval: int = OTP_POLL_INTERVAL,
) -> Optional[str]:
    """Poll the IMAP inbox for an OpenTable verification code.

    Only searches *unseen* emails.  Call `clear_existing_otp_emails`
    before triggering the OTP to avoid stale codes.

    Returns the code string, or ``None`` if not found within *timeout*.
    """
    logger.info(
        "Polling IMAP for OpenTable OTP (timeout=%ds, interval=%ds)",
        timeout, poll_interval,
    )
    logger.debug("  IMAP host: %s, user: %s", imap_host, imap_user)

    start = time.time()
    poll_count = 0

    while time.time() - start < timeout:
        poll_count += 1
        try:
            code = _check_inbox_unseen(imap_host, imap_user, imap_password)
            if code:
                elapsed = time.time() - start
                logger.info(
                    "Found OTP code: %s (poll #%d, %.1f s elapsed)",
                    code, poll_count, elapsed,
                )
                return code
        except Exception:
            logger.exception("IMAP check #%d failed — will retry", poll_count)

        elapsed = time.time() - start
        remaining = timeout - elapsed
        if remaining <= 0:
            break
        wait = min(poll_interval, remaining)
        logger.info(
            "No OTP yet — poll #%d, waiting %.0f s (%.0f s remaining of %d s)",
            poll_count, wait, remaining, timeout,
        )
        time.sleep(wait)

    logger.error(
        "OTP not found after %d polls in %d seconds", poll_count, timeout
    )
    return None


# ── Internal helpers ──────────────────────────────────────────────────


def _check_inbox_unseen(
    imap_host: str,
    imap_user: str,
    imap_password: str,
) -> Optional[str]:
    """Connect to IMAP and look for *unseen* OpenTable OTP emails."""
    conn = imaplib.IMAP4_SSL(imap_host, 993)
    try:
        conn.login(imap_user, imap_password)
        conn.select("INBOX")

        _, data = conn.search(None, '(UNSEEN FROM "opentable")')

        if not data or not data[0]:
            logger.debug("No unseen OpenTable emails in inbox")
            return None

        msg_ids = data[0].split()
        logger.info("Found %d unseen OpenTable email(s) — scanning for OTP", len(msg_ids))

        for msg_id in reversed(msg_ids):  # most-recent first
            _, msg_data = conn.fetch(msg_id, "(RFC822)")
            if not msg_data or not msg_data[0]:
                continue

            raw_email = msg_data[0][1]
            if isinstance(raw_email, bytes):
                msg = email.message_from_bytes(raw_email)
            else:
                msg = email.message_from_string(raw_email)

            subject = _decode_header(msg.get("Subject", ""))
            from_addr = _decode_header(msg.get("From", ""))
            logger.debug("Unseen email — From: %s | Subject: %s", from_addr, subject)

            if not _is_otp_email(subject):
                logger.debug("Subject did not match OTP keywords — skipping")
                continue

            logger.debug("Found potential OTP email: %s", subject)

            body = _get_email_body(msg)
            code = _extract_otp_code(body)
            if code:
                # Mark as read so we don't pick it up again
                conn.store(msg_id, "+FLAGS", "\\Seen")
                return code
            else:
                logger.debug("Could not extract OTP code from email body")

        return None
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def _is_otp_email(subject: str) -> bool:
    """Check if an email subject looks like an OTP email from OpenTable.

    Since we already filter IMAP search to ``FROM "opentable"`` and only
    look at *unseen* messages (after clearing old ones), we can afford to
    be fairly permissive here.
    """
    subject_lower = subject.lower()
    otp_keywords = [
        "verification code",
        "verify",
        "confirm",
        "sign in",
        "sign-in",
        "login",
        "log in",
        "confirmation code",
        "security code",
        "one-time",
        "otp",
        "code",
    ]
    return any(kw in subject_lower for kw in otp_keywords)


def _extract_otp_code(text: str) -> Optional[str]:
    """Extract a numeric OTP code from email body text.

    OpenTable typically sends a 6-digit numeric code.
    """
    if not text:
        return None

    patterns = [
        r"(?:code|pin|otp)\s*(?:is|:)\s*(\d{4,8})",
        r"(?:enter|use)\s+(?:the\s+)?(?:code\s+)?(\d{4,8})",
        r"(?:verification\s+code)\s*[:\s]+(\d{4,8})",
        # Standalone prominent 6-digit number (common OTP length)
        r"\b(\d{6})\b",
    ]

    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return match.group(1)

    return None


def _get_email_body(msg: email.message.Message) -> str:
    """Extract the text body from an email message."""
    body = ""

    if msg.is_multipart():
        for part in msg.walk():
            content_type = part.get_content_type()
            content_disposition = str(part.get("Content-Disposition", ""))

            if "attachment" in content_disposition:
                continue

            if content_type == "text/plain":
                payload = part.get_payload(decode=True)
                if payload:
                    charset = part.get_content_charset() or "utf-8"
                    body += payload.decode(charset, errors="replace")
            elif content_type == "text/html" and not body:
                payload = part.get_payload(decode=True)
                if payload:
                    charset = part.get_content_charset() or "utf-8"
                    html = payload.decode(charset, errors="replace")
                    body += re.sub(r"<[^>]+>", " ", html)
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            body = payload.decode(charset, errors="replace")

    return body


def _decode_header(value: str) -> str:
    """Decode an email header value that may be encoded."""
    if not value:
        return ""
    parts = decode_header(value)
    decoded_parts = []
    for data, charset in parts:
        if isinstance(data, bytes):
            decoded_parts.append(data.decode(charset or "utf-8", errors="replace"))
        else:
            decoded_parts.append(data)
    return "".join(decoded_parts)
