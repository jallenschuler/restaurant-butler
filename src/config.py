"""Configuration loading from YAML config and environment variables."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Optional

import yaml
from dotenv import load_dotenv

logger = logging.getLogger(__name__)

from .catalogs import load_catalogs, merge_restaurant_ref


def _normalize_time(t: str) -> str:
    """Convert a time string to 24-hour HH:MM format.

    Accepts both ``"5:30 PM"`` / ``"7:00 pm"`` (12-hour) and ``"17:30"``
    (24-hour) styles so the config file stays human-readable while the
    rest of the codebase always works with 24-hour strings.
    """
    t = t.strip()
    # Already 24-hour (e.g. "17:30")
    if "am" not in t.lower() and "pm" not in t.lower():
        return t
    # Parse 12-hour → 24-hour
    for fmt in ("%I:%M %p", "%I:%M%p"):
        try:
            return datetime.strptime(t, fmt).strftime("%H:%M")
        except ValueError:
            continue
    raise ValueError(f"Unrecognised time format: {t!r}")


def _parse_enabled_flag(value: object, *, context: str) -> bool:
    """Parse an optional per-entry ``enabled`` flag.

    Missing values default to ``True`` so existing configs keep working.
    """
    if value is None:
        return True
    if isinstance(value, bool):
        return value
    raise ValueError(f"{context}.enabled must be a boolean, got {value!r}")


@dataclass
class RestaurantConfig:
    name: str
    url: str
    advance_days: int = 42
    time_preferences: list[str] = field(default_factory=lambda: ["5:30 PM", "7:00 PM", "8:30 PM"])
    day_preferences: list[str] = field(
        default_factory=lambda: ["thursday", "friday", "saturday"]
    )
    party_size: int = 2
    max_per_week: int = 1
    max_per_month: int = 2
    min_days_between: int = 5
    requires_credit_card: bool = False
    seating_preference: str = ""  # e.g. "Bar Seating", "Patio", "Communal Seating"

    def __post_init__(self) -> None:
        # Normalise time preferences to 24-hour format for internal use
        self.time_preferences = [_normalize_time(t) for t in self.time_preferences]


@dataclass
class EmailConfig:
    enabled: bool = True
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    SMTP_EMAIL: str = ""
    smtp_password: str = ""
    recipient: str = ""


@dataclass
class OpenTableCredentials:
    email: str = ""
    # IMAP credentials to read the OTP code (OpenTable is passwordless now).
    # In the recommended setup, OpenTable OTP emails are forwarded from
    # OPENTABLE_EMAIL → SMTP_EMAIL, and the bot reads them from the SMTP_EMAIL
    # inbox via IMAP using a Gmail app password.
    imap_host: str = "imap.gmail.com"
    imap_user: str = ""  # defaults to SMTP_EMAIL
    imap_password: str = ""  # defaults to SMTP_PASSWORD (Gmail app password)

    # Phone number (used when OpenTable asks for one during booking)
    phone_number: str = ""

    # Credit card details (used when OpenTable shows a raw CC form
    # instead of using a card already on file)
    cc_number: str = ""
    cc_exp_month: str = ""   # e.g. "03"
    cc_exp_year: str = ""    # e.g. "2028"
    cc_cvv: str = ""
    cc_name: str = ""        # cardholder name
    cc_zip: str = ""         # billing ZIP code


@dataclass
class BlackoutConfig:
    """Global blackout dates/ranges where the butler must NOT book reservations.

    Applies to *both* snipe mode and quest mode.
    """

    dates: set[date] = field(default_factory=set)
    ranges: list[tuple[date, date]] = field(default_factory=list)  # inclusive

    def is_blackout(self, d: date) -> bool:
        if d in self.dates:
            return True
        for start, end in self.ranges:
            if start <= d <= end:
                return True
        return False

    @classmethod
    def from_raw(cls, raw: object) -> "BlackoutConfig":
        """Parse YAML `blackouts:` entries into a normalized config.

        Supported forms (repeatable):
          - Single ISO date: 2026-03-08
          - Range as mapping: {start: 2026-03-08, end: 2026-03-14}
          - Range as 2-item list: [2026-03-08, 2026-03-14]
        """
        if raw is None:
            return cls()
        if not isinstance(raw, list):
            raise ValueError(
                "blackouts must be a list (entries are ISO dates or {start,end} ranges)"
            )

        dates_out: set[date] = set()
        ranges_out: list[tuple[date, date]] = []

        def _coerce_date(value: object) -> date:
            if isinstance(value, datetime):
                return value.date()
            if isinstance(value, date):
                return value
            if isinstance(value, str):
                return date.fromisoformat(value)
            raise ValueError(f"Unsupported blackout date value: {value!r}")

        for entry in raw:
            if isinstance(entry, (date, datetime, str)):
                dates_out.add(_coerce_date(entry))
                continue

            if isinstance(entry, dict):
                if "start" not in entry or "end" not in entry:
                    raise ValueError(
                        f"Blackout range mapping must include start/end, got: {entry!r}"
                    )
                start = _coerce_date(entry["start"])
                end = _coerce_date(entry["end"])
                if start > end:
                    raise ValueError(f"Blackout range start > end: {start} > {end}")
                ranges_out.append((start, end))
                continue

            if isinstance(entry, (list, tuple)) and len(entry) == 2:
                start = _coerce_date(entry[0])
                end = _coerce_date(entry[1])
                if start > end:
                    raise ValueError(f"Blackout range start > end: {start} > {end}")
                ranges_out.append((start, end))
                continue

            raise ValueError(
                "Unsupported blackouts entry. Use ISO date, {start,end}, or [start,end]. "
                f"Got: {entry!r}"
            )

        ranges_out.sort(key=lambda r: (r[0], r[1]))
        return cls(dates=dates_out, ranges=ranges_out)


@dataclass
class RetentionConfig:
    """Retention / garbage collection policy (debug artifacts + history).

    This prevents unbounded growth of files like screenshots and log files.
    """

    # Debug artifacts
    screenshots_keep_days: Optional[int] = 7
    screenshots_keep_last: Optional[int] = 500
    logs_keep_days: Optional[int] = 30
    logs_keep_last: Optional[int] = None

    # DB history (bookings are NOT pruned)
    db_attempts_keep_days: Optional[int] = 180
    db_quest_checks_keep_days: Optional[int] = 180

    # Quest YAML archival (optional; these files are small, so disabled by default)
    quests_completed_keep_days: Optional[int] = None
    quests_expired_keep_days: Optional[int] = None

    @classmethod
    def from_raw(cls, raw: object) -> "RetentionConfig":
        """Parse YAML `retention:` block into a normalized config."""
        if raw is None:
            return cls()
        if not isinstance(raw, dict):
            raise ValueError("retention must be a mapping (see config/global.yaml examples)")

        def _coerce_int_or_none(name: str, value: object) -> Optional[int]:
            if value is None:
                return None
            if isinstance(value, bool):
                raise ValueError(f"retention.{name} must be an int or null, got bool")
            if isinstance(value, int):
                if value < 0:
                    raise ValueError(f"retention.{name} must be >= 0 (or null), got {value}")
                return value
            raise ValueError(f"retention.{name} must be an int or null, got {value!r}")

        screenshots = raw.get("screenshots", {})
        logs = raw.get("logs", {})
        db = raw.get("db", {})
        quests = raw.get("quests", {})

        if screenshots is None:
            screenshots = {}
        if logs is None:
            logs = {}
        if db is None:
            db = {}
        if quests is None:
            quests = {}

        if not isinstance(screenshots, dict):
            raise ValueError("retention.screenshots must be a mapping")
        if not isinstance(logs, dict):
            raise ValueError("retention.logs must be a mapping")
        if not isinstance(db, dict):
            raise ValueError("retention.db must be a mapping")
        if not isinstance(quests, dict):
            raise ValueError("retention.quests must be a mapping")

        return cls(
            screenshots_keep_days=_coerce_int_or_none(
                "screenshots.keep_days", screenshots.get("keep_days", cls.screenshots_keep_days)
            ),
            screenshots_keep_last=_coerce_int_or_none(
                "screenshots.keep_last", screenshots.get("keep_last", cls.screenshots_keep_last)
            ),
            logs_keep_days=_coerce_int_or_none("logs.keep_days", logs.get("keep_days", cls.logs_keep_days)),
            logs_keep_last=_coerce_int_or_none("logs.keep_last", logs.get("keep_last", cls.logs_keep_last)),
            db_attempts_keep_days=_coerce_int_or_none(
                "db.attempts_keep_days", db.get("attempts_keep_days", cls.db_attempts_keep_days)
            ),
            db_quest_checks_keep_days=_coerce_int_or_none(
                "db.quest_checks_keep_days", db.get("quest_checks_keep_days", cls.db_quest_checks_keep_days)
            ),
            quests_completed_keep_days=_coerce_int_or_none(
                "quests.completed_keep_days", quests.get("completed_keep_days", cls.quests_completed_keep_days)
            ),
            quests_expired_keep_days=_coerce_int_or_none(
                "quests.expired_keep_days", quests.get("expired_keep_days", cls.quests_expired_keep_days)
            ),
        )


@dataclass
class AppConfig:
    restaurants: list[RestaurantConfig] = field(default_factory=list)
    email: EmailConfig = field(default_factory=EmailConfig)
    credentials: OpenTableCredentials = field(default_factory=OpenTableCredentials)
    blackouts: BlackoutConfig = field(default_factory=BlackoutConfig)
    retention: RetentionConfig = field(default_factory=RetentionConfig)
    data_dir: Path = Path("data")
    log_dir: Path = Path("logs")
    session_dir: Path = Path("data/sessions")
    dry_run: bool = False
    headed: bool = False


def load_config(
    config_path: str = "config",
    env_path: Optional[str] = None,
) -> AppConfig:
    """Load configuration from YAML file and environment variables.

    Environment variables override YAML values for credentials and secrets.
    """
    # Load .env file if it exists
    if env_path:
        load_dotenv(env_path)
    else:
        load_dotenv()  # loads from .env in cwd by default

    # Load YAML config(s)
    config_root = Path(config_path)
    raw_global: dict = {}
    raw_sniper: dict = {}

    if config_root.is_dir():
        global_file = config_root / "global.yaml"
        sniper_file = config_root / "sniper.yaml"

        if not global_file.exists():
            raise FileNotFoundError(
                f"Global config not found: {global_file} (expected in directory {config_root})"
            )
        if not sniper_file.exists():
            raise FileNotFoundError(
                f"Sniper config not found: {sniper_file} (expected in directory {config_root})"
            )

        with open(global_file) as f:
            raw_global = yaml.safe_load(f) or {}
        with open(sniper_file) as f:
            raw_sniper = yaml.safe_load(f) or {}

        loaded_from = f"{config_root} (global.yaml + sniper.yaml)"
    else:
        # Legacy single-file configuration (pre-split). The same YAML contained both
        # global settings and snipe restaurants.
        if not config_root.exists():
            raise FileNotFoundError(f"Config path not found: {config_path}")
        with open(config_root) as f:
            raw = yaml.safe_load(f) or {}
        raw_global = raw
        raw_sniper = raw
        loaded_from = str(config_root)

    # Parse global blackouts (global.yaml)
    blackouts = BlackoutConfig.from_raw(raw_global.get("blackouts", []))
    retention = RetentionConfig.from_raw(raw_global.get("retention"))

    # Parse restaurants (sniper.yaml)
    catalogs = load_catalogs()
    restaurants = []
    disabled_restaurants = 0
    for idx, r in enumerate(raw_sniper.get("restaurants", [])):
        if not isinstance(r, dict):
            raise ValueError(f"Restaurant entry must be a mapping, got: {r!r}")
        enabled = _parse_enabled_flag(
            r.get("enabled", True),
            context=f"restaurants[{idx}]",
        )
        if not enabled:
            disabled_restaurants += 1
            logger.info(
                "Skipping disabled snipe restaurant entry: %s",
                r.get("ref") or r.get("name") or f"restaurants[{idx}]",
            )
            continue

        expanded = merge_restaurant_ref(
            {k: v for k, v in r.items() if k != "enabled"},
            catalogs,
        )
        restaurants.append(RestaurantConfig(**expanded))

    # Parse email config from YAML (global.yaml), then override with env vars
    email_raw = raw_global.get("notifications", {}).get("email", {})
    email = EmailConfig(
        enabled=email_raw.get("enabled", True),
        smtp_host=email_raw.get("smtp_host", "smtp.gmail.com"),
        smtp_port=email_raw.get("smtp_port", 587),
        SMTP_EMAIL=os.getenv("SMTP_EMAIL", email_raw.get("SMTP_EMAIL", "")),
        smtp_password=os.getenv("SMTP_PASSWORD", email_raw.get("smtp_password", "")),
        recipient=os.getenv(
            "NOTIFICATION_EMAIL", email_raw.get("recipient", "")
        ),
    )

    # OpenTable credentials
    ot_email = os.getenv("OPENTABLE_EMAIL", "")

    # IMAP is used to read OTP verification emails.  The user forwards
    # OpenTable emails from their OT account to the SMTP/notifications
    # Gmail account, so IMAP defaults to the SMTP credentials.
    smtp_email = os.getenv("SMTP_EMAIL", "")
    smtp_pass = os.getenv("SMTP_PASSWORD", "")

    # Treat empty-string overrides as "unset" so placeholder env vars like
    # IMAP_PASSWORD= don't accidentally disable the intended SMTP_* fallback.
    imap_host = os.getenv("IMAP_HOST") or "imap.gmail.com"
    imap_user = os.getenv("IMAP_USER") or smtp_email
    imap_password = os.getenv("IMAP_PASSWORD") or smtp_pass

    credentials = OpenTableCredentials(
        email=ot_email,
        imap_host=imap_host,
        imap_user=imap_user,
        imap_password=imap_password,
        phone_number=os.getenv("PHONE_NUMBER", ""),
        cc_number=os.getenv("CC_NUMBER", ""),
        cc_exp_month=os.getenv("CC_EXP_MONTH", ""),
        cc_exp_year=os.getenv("CC_EXP_YEAR", ""),
        cc_cvv=os.getenv("CC_CVV", ""),
        cc_name=os.getenv("CC_NAME", ""),
        cc_zip=os.getenv("CC_ZIP", ""),
    )

    app = AppConfig(
        restaurants=restaurants,
        email=email,
        credentials=credentials,
        blackouts=blackouts,
        retention=retention,
    )

    # ── Log loaded configuration summary ──────────────────────────────
    logger.info("Configuration loaded from %s", loaded_from)
    logger.info(
        "  Restaurants: %d enabled%s",
        len(restaurants),
        f", {disabled_restaurants} disabled" if disabled_restaurants else "",
    )
    for r in restaurants:
        logger.info(
            "    • %s  advance=%dd  party=%d  times=%s  days=%s",
            r.name, r.advance_days, r.party_size,
            r.time_preferences, r.day_preferences,
        )
        logger.info(
            "      constraints: max %d/week, max %d/month, min %d days between",
            r.max_per_week, r.max_per_month, r.min_days_between,
        )
        if r.requires_credit_card:
            logger.info("      requires credit card hold: yes")
    logger.info(
        "  Notifications: %s (recipient=%s)",
        "enabled" if email.enabled else "disabled",
        email.recipient or "(not set)",
    )
    logger.info(
        "  OpenTable account: %s",
        credentials.email or "(OPENTABLE_EMAIL not set)",
    )
    logger.info(
        "  IMAP: user=%s host=%s (password %s)",
        credentials.imap_user or "(not set)",
        credentials.imap_host,
        "set" if credentials.imap_password else "NOT set",
    )
    logger.info(
        "  Phone: %s",
        credentials.phone_number or "(PHONE_NUMBER not set)",
    )
    logger.info(
        "  Credit card: %s (name %s, zip %s)",
        f"****{credentials.cc_number[-4:]}" if len(credentials.cc_number) >= 4 else "(CC_NUMBER not set)",
        "set" if credentials.cc_name else "NOT set",
        "set" if credentials.cc_zip else "NOT set",
    )
    if blackouts.dates or blackouts.ranges:
        logger.info(
            "  Blackouts: %d date(s), %d range(s)",
            len(blackouts.dates),
            len(blackouts.ranges),
        )
    else:
        logger.info("  Blackouts: none configured")

    logger.info(
        "  Retention: screenshots=%s days/%s files, logs=%s days, db(attempts=%s days, quest_checks=%s days)",
        retention.screenshots_keep_days if retention.screenshots_keep_days is not None else "∞",
        retention.screenshots_keep_last if retention.screenshots_keep_last is not None else "∞",
        retention.logs_keep_days if retention.logs_keep_days is not None else "∞",
        retention.db_attempts_keep_days if retention.db_attempts_keep_days is not None else "∞",
        retention.db_quest_checks_keep_days if retention.db_quest_checks_keep_days is not None else "∞",
    )

    return app
