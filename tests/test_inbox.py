"""Tests for the shared WhatsApp inbox writer.

The fake cursor implements just enough of the two inbox tables to check the
write pattern: conversation reuse/create, bubble insert, sidebar refresh and
the idempotency rules. No database is required.
"""

import contextlib
from datetime import date, datetime

import pytest

from renewal_system.models import database
from renewal_system.services import inbox
from renewal_system.services.automation import render_reminder_text
from renewal_system.services.inbox import (
    normalize_inbox_phone,
    record_outbound_reminder,
    reminder_message_id,
)


class FakeIntegrityError(Exception):
    errno = 1062


class FakeCursor:
    def __init__(self, conversations=None, messages=None):
        self.conversations = conversations if conversations is not None else []
        self.messages = messages if messages is not None else []
        self.statements = []
        self.lastrowid = None
        self._result = None

    # -- helpers ---------------------------------------------------------
    @staticmethod
    def _sql(sql):
        return " ".join(sql.split())

    def _next_id(self, rows):
        return max([r["id"] for r in rows] or [0]) + 1

    # -- dbapi -----------------------------------------------------------
    def execute(self, sql, params=None):
        sql = self._sql(sql)
        params = params or ()
        self.statements.append((sql, params))
        self._result = None

        if sql.startswith("SELECT id, opted_out FROM whatsapp_conversations WHERE phone = %s"):
            match = next((c for c in self.conversations if c["phone"] == params[0]), None)
            self._result = {"id": match["id"], "opted_out": match["opted_out"]} if match else None

        elif sql.startswith("SELECT id, opted_out FROM whatsapp_conversations WHERE RIGHT(phone, 10)"):
            match = next((c for c in self.conversations if c["phone"][-10:] == params[0]), None)
            self._result = {"id": match["id"], "opted_out": match["opted_out"]} if match else None

        elif sql.startswith("SELECT id FROM whatsapp_conversations WHERE id = %s"):
            match = next((c for c in self.conversations if c["id"] == params[0]), None)
            self._result = {"id": match["id"]} if match else None

        elif sql.startswith("INSERT INTO whatsapp_conversations"):
            new_id = self._next_id(self.conversations)
            self.conversations.append({
                "id": new_id,
                "phone": params[0],
                "customer_name": params[1],
                "last_message": params[2],
                "last_message_at": params[3],
                "last_customer_message_at": None,
                "unread_count": 0,
                "needs_human": 0,
                "opted_out": 0,
                "updated_at": params[4],
            })
            self.lastrowid = new_id

        elif sql.startswith("SELECT id FROM whatsapp_messages WHERE whatsapp_message_id = %s"):
            match = next((m for m in self.messages if m["whatsapp_message_id"] == params[0]), None)
            self._result = {"id": match["id"]} if match else None

        elif sql.startswith("INSERT INTO whatsapp_messages"):
            wamid = params[1]
            if any(m["whatsapp_message_id"] == wamid for m in self.messages):
                raise FakeIntegrityError("Duplicate entry")
            new_id = self._next_id(self.messages)
            self.messages.append({
                "id": new_id,
                "conversation_id": params[0],
                "whatsapp_message_id": wamid,
                "sender_type": params[2],
                "phone": params[3],
                "message_text": params[4],
                "message_type": params[5],
                "status": params[6],
            })
            self.lastrowid = new_id

        elif sql.startswith("UPDATE whatsapp_conversations SET last_message"):
            match = next(c for c in self.conversations if c["id"] == params[3])
            match["last_message"] = params[0]
            match["last_message_at"] = params[1]
            match["updated_at"] = params[2]

        else:  # pragma: no cover - guards against SQL drift
            raise AssertionError(f"unexpected SQL: {sql}")

    def fetchone(self):
        return self._result

    def fetchall(self):
        return self._result or []

    def close(self):
        pass


@contextlib.contextmanager
def fake_db(cursor):
    yield cursor


@pytest.fixture
def cursor(monkeypatch):
    cur = FakeCursor()
    monkeypatch.setattr(database, "get_db_cursor", lambda config, dictionary=True: fake_db(cur))
    return cur


class Cfg:
    pass


NOW = datetime(2026, 3, 4, 9, 30)


# ------------------------------------------------------------------ phones

@pytest.mark.parametrize("raw,expected", [
    ("9876543210", "9876543210"),
    ("+91 98765 43210", "9876543210"),
    ("919876543210", "9876543210"),
    ("09876543210", "9876543210"),
    ("91-98765-43210", "9876543210"),
])
def test_normalize_inbox_phone(raw, expected):
    assert normalize_inbox_phone(raw) == expected


@pytest.mark.parametrize("raw", [None, "", "abc", "12345", "999999999999"])
def test_normalize_inbox_phone_rejects(raw):
    assert normalize_inbox_phone(raw) == ""


def test_reminder_id_is_deterministic_per_minute():
    assert reminder_message_id(7, NOW) == "reminder-7-202603040930"
    assert reminder_message_id(7, NOW) == reminder_message_id(7, NOW)


# ------------------------------------------------- conversation + thread

def test_creates_conversation_and_bubble_in_one_flow(cursor):
    result = record_outbound_reminder(
        Cfg(), "+91 98765 43210", "Asha",
        "Hi Asha, your 500GB plan expires today.",
    )

    assert result["status"] == "sent"
    assert result["whatsapp_message_id"].startswith(
        f"reminder-{result['conversation_id']}-")

    conv = cursor.conversations[0]
    assert conv["phone"] == "9876543210"
    assert conv["last_message"] == "Hi Asha, your 500GB plan expires today."
    assert conv["unread_count"] == 0
    assert conv["last_customer_message_at"] is None
    assert conv["needs_human"] == 0

    msg = cursor.messages[0]
    assert msg["conversation_id"] == conv["id"] == result["conversation_id"]
    assert msg["sender_type"] == "ai"
    assert msg["message_type"] == "text"
    assert msg["status"] == "sent"
    assert msg["phone"] == "9876543210"


def test_reuses_existing_conversation_and_refreshes_sidebar(cursor):
    cursor.conversations.append({
        "id": 42, "phone": "9876543210", "customer_name": "Asha",
        "last_message": "old", "last_message_at": "old",
        "last_customer_message_at": "2026-03-01 10:00:00",
        "unread_count": 3, "needs_human": 1, "opted_out": 0, "updated_at": "old",
    })

    result = record_outbound_reminder(Cfg(), "9876543210", "Asha", "Reminder text")

    assert result["conversation_id"] == 42
    assert len(cursor.conversations) == 1          # no duplicate sidebar row
    conv = cursor.conversations[0]
    assert conv["last_message"] == "Reminder text"
    # The preview is written on the inbox app's clock (IST wall clock), not on
    # the MySQL session clock, so the row sorts where the inbox expects it.
    assert isinstance(conv["last_message_at"], datetime)
    assert conv["last_message_at"] == conv["updated_at"]
    expected = datetime.now(inbox._INBOX_TZ).replace(tzinfo=None)
    assert abs((conv["last_message_at"] - expected).total_seconds()) < 120
    # Outbound reminders must not disturb these three.
    assert conv["unread_count"] == 3
    assert conv["needs_human"] == 1
    assert conv["last_customer_message_at"] == "2026-03-01 10:00:00"


def test_finds_legacy_91_number(cursor):
    cursor.conversations.append({
        "id": 9, "phone": "919876543210", "customer_name": "Legacy",
        "last_message": "old", "last_message_at": "old",
        "last_customer_message_at": None, "unread_count": 0,
        "needs_human": 0, "opted_out": 0, "updated_at": "old",
    })

    result = record_outbound_reminder(Cfg(), "9876543210", "Legacy", "Reminder")

    assert result["conversation_id"] == 9
    assert len(cursor.conversations) == 1
    assert cursor.messages[0]["conversation_id"] == 9


def test_opted_out_number_is_skipped(cursor):
    cursor.conversations.append({
        "id": 5, "phone": "9876543210", "customer_name": "Asha",
        "last_message": "old", "last_message_at": "old",
        "last_customer_message_at": None, "unread_count": 0,
        "needs_human": 0, "opted_out": 1, "updated_at": "old",
    })

    result = record_outbound_reminder(Cfg(), "9876543210", "Asha", "Reminder")

    assert result["status"] == "skipped_opted_out"
    assert cursor.messages == []
    assert cursor.conversations[0]["last_message"] == "old"


def test_invalid_phone_writes_nothing(cursor):
    result = record_outbound_reminder(Cfg(), "abc", "Asha", "Reminder")

    assert result["status"] == "skipped_invalid_phone"
    assert cursor.messages == []
    assert cursor.conversations == []


def test_replayed_wamid_does_not_create_second_bubble(cursor):
    first = record_outbound_reminder(
        Cfg(), "9876543210", "Asha", "Reminder", whatsapp_message_id="wamid.ABC")
    second = record_outbound_reminder(
        Cfg(), "9876543210", "Asha", "Reminder", whatsapp_message_id="wamid.ABC")

    assert first["status"] == "sent"
    assert second["status"] == "duplicate"
    assert len(cursor.messages) == 1


def test_meta_wamid_is_stored_verbatim(cursor):
    result = record_outbound_reminder(
        Cfg(), "9876543210", "Asha", "Reminder",
        whatsapp_message_id="wamid.HBgLOTE3")

    assert result["whatsapp_message_id"] == "wamid.HBgLOTE3"
    assert cursor.messages[0]["whatsapp_message_id"] == "wamid.HBgLOTE3"


# ------------------------------------------------------ rendered reminder

def test_render_reminder_text_today():
    record = {"customer_name": "Asha",
              "plan_name": "Countrylink_500GB_50Mbps_therafter10Mbps_FUP",
              "expiry_date": date(2026, 3, 4)}
    text = render_reminder_text(record, "recharge_today1")
    assert "Asha" in text and "500GB 50Mbps" in text and "expires today" in text


def test_render_reminder_text_expired_includes_date():
    record = {"customer_name": "Asha",
              "plan_name": "Countrylink_20Mbps_UL",
              "expiry_date": date(2026, 3, 1)}
    text = render_reminder_text(record, "pack_expiry_alert")
    assert "2026-03-01" in text and "expired on" in text


def test_render_reminder_text_upcoming():
    record = {"customer_name": "Asha",
              "plan_name": "Countrylink_300GB_50Mbps_therafter10Mbps_FUP",
              "expiry_date": date(2026, 3, 6)}
    text = render_reminder_text(record, "expiry_to_date")
    assert "2026-03-06" in text and "expiring on" in text
