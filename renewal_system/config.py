"""Configuration for the Renewal Campaign System.

Loads settings from environment variables / .env file.
"""

import os
from dataclasses import dataclass, field
from typing import Optional

from dotenv import load_dotenv

load_dotenv(override=False)


@dataclass
class Config:
    """Application configuration loaded from environment.

    Supports multiple env var naming conventions:
    - DB_HOST / MYSQL_HOST
    - DB_USER / MYSQL_USER
    - DB_PASSWORD / MYSQL_PASSWORD
    - DB_NAME / MYSQL_DATABASE
    """

    # MySQL Database (check DB_* first, then MYSQL_*, then IMS_MYSQL_*)
    MYSQL_HOST: str = field(default_factory=lambda: (
        os.environ.get("DB_HOST")
        or os.environ.get("MYSQL_HOST")
        or os.environ.get("IMS_MYSQL_HOST")
        or os.environ.get("MYSQL_DB_HOST")
        or "localhost"
    ))
    MYSQL_PORT: int = field(default_factory=lambda: int(
        os.environ.get("DB_PORT")
        or os.environ.get("MYSQL_PORT")
        or os.environ.get("IMS_MYSQL_PORT")
        or os.environ.get("MYSQL_DB_PORT")
        or "3306"
    ))
    MYSQL_USER: str = field(default_factory=lambda: (
        os.environ.get("DB_USER")
        or os.environ.get("MYSQL_USER")
        or os.environ.get("IMS_MYSQL_USER")
        or os.environ.get("MYSQL_DB_USER")
        or ""
    ))
    MYSQL_PASSWORD: str = field(default_factory=lambda: (
        os.environ.get("DB_PASSWORD")
        or os.environ.get("MYSQL_PASSWORD")
        or os.environ.get("IMS_MYSQL_PASSWORD")
        or os.environ.get("MYSQL_DB_PASSWORD")
        or ""
    ))
    MYSQL_DATABASE: str = field(default_factory=lambda: (
        os.environ.get("DB_NAME")
        or os.environ.get("MYSQL_DATABASE")
        or os.environ.get("IMS_MYSQL_DB")
        or os.environ.get("MYSQL_DB_NAME")
        or "countrylinks_user_database"
    ))

    # WhatsApp Cloud API
    WHATSAPP_TOKEN: str = field(default_factory=lambda: os.environ.get("WHATSAPP_TOKEN", ""))
    WHATSAPP_PHONE_ID: str = field(default_factory=lambda: os.environ.get("WHATSAPP_PHONE_ID", ""))
    WHATSAPP_API_VERSION: str = field(default_factory=lambda: os.environ.get("WHATSAPP_API_VERSION", "v21.0"))
    WHATSAPP_VERIFY_TOKEN: str = field(default_factory=lambda: (
        os.environ.get("WHATSAPP_VERIFY_TOKEN")
        or os.environ.get("WHATSAPP_WEBHOOK_VERIFY_TOKEN")
        or os.environ.get("WEBHOOK_VERIFY_TOKEN")
        or ""
    ))

    # Duplicate protection
    DUPLICATE_INTERVAL_HOURS: int = field(
        default_factory=lambda: int(os.environ.get("DUPLICATE_INTERVAL_HOURS", "24"))
    )

    # App settings
    SECRET_KEY: str = field(default_factory=lambda: os.environ.get("SECRET_KEY", "change-me-in-production"))
    DEBUG: bool = field(default_factory=lambda: os.environ.get("DEBUG", "false").lower() == "true")

    # ---- Automated daily reminders (see AUTOMATION.md) ----
    # Master switch. Cron is a no-op unless this is true.
    AUTOMATION_ENABLED: bool = field(
        default_factory=lambda: os.environ.get("AUTOMATION_ENABLED", "false").lower() == "true"
    )
    # Timezone used to decide what "today" means for the cron job.
    AUTOMATION_TIMEZONE: str = field(
        default_factory=lambda: os.environ.get("AUTOMATION_TIMEZONE", "Asia/Kolkata")
    )
    # One template per bucket. Buckets are chosen by expiry_date SQL, not by
    # the stored category column, so a stale sync cannot send a wrong message.
    AUTOMATION_TODAY_TEMPLATE: str = field(
        default_factory=lambda: os.environ.get("AUTOMATION_TODAY_TEMPLATE", "recharge_today1")
    )
    AUTOMATION_EXPIRED_TEMPLATE: str = field(
        default_factory=lambda: os.environ.get("AUTOMATION_EXPIRED_TEMPLATE", "pack_expiry_alert")
    )
    AUTOMATION_UPCOMING_TEMPLATE: str = field(
        default_factory=lambda: os.environ.get("AUTOMATION_UPCOMING_TEMPLATE", "expiry_to_date")
    )
    # How many days past expiry the expired reminder keeps going out.
    EXPIRED_LOOKBACK_DAYS: int = field(
        default_factory=lambda: int(os.environ.get("EXPIRED_LOOKBACK_DAYS", "3"))
    )
    # How many days ahead the upcoming reminder reaches.
    UPCOMING_WINDOW_DAYS: int = field(
        default_factory=lambda: int(os.environ.get("UPCOMING_WINDOW_DAYS", "3"))
    )
    # Skip a customer who already received this template recently (covers
    # manual sends from the dashboard too). Must stay below the gap between
    # the morning and evening runs.
    AUTO_DEDUPE_HOURS: int = field(
        default_factory=lambda: int(os.environ.get("AUTO_DEDUPE_HOURS", "6"))
    )
    # Safety limits for a single day / single run.
    AUTOMATION_DAILY_CAP: int = field(
        default_factory=lambda: int(os.environ.get("AUTOMATION_DAILY_CAP", "1000"))
    )
    AUTOMATION_BATCH_LIMIT: int = field(
        default_factory=lambda: int(os.environ.get("AUTOMATION_BATCH_LIMIT", "500"))
    )
    AUTOMATION_SEND_DELAY_SECONDS: float = field(
        default_factory=lambda: float(os.environ.get("AUTOMATION_SEND_DELAY_SECONDS", "0.3"))
    )
    # Mirror every automated reminder into the shared WhatsApp inbox
    # (whatsapp_conversations + whatsapp_messages) so it appears in the
    # CountryLink inbox sidebar and chat thread. Failures never block a send.
    INBOX_SYNC_ENABLED: bool = field(
        default_factory=lambda: os.environ.get("INBOX_SYNC_ENABLED", "true").lower() == "true"
    )

    # Templates mapping
    TEMPLATE_MAP: dict = field(default_factory=lambda: {
        "expired": "pack_expiry_alert",
        "today": "recharge_today1",
        "upcoming": "expiry_to_date",
    })


config = Config()
