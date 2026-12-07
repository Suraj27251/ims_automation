"""Unit tests for the automated reminder service.

These exercise the pure helpers and the target-selection SQL. No database or
network access is required.
"""

import contextlib
from datetime import date, datetime

import pytest

from renewal_system.models import database
from renewal_system.services import automation
from renewal_system.services.automation import (
    _select_targets,
    _target_params,
    build_template_params,
    normalize_phone,
)


class FakeCursor:
    """Minimal cursor that records the last executed statement."""

    def __init__(self, rows=None):
        self.rows = rows or []
        self.queries = []

    def execute(self, sql, params=None):
        self.queries.append((" ".join(sql.split()), params))

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


class FakeConfig:
    EXPIRED_LOOKBACK_DAYS = 3
    UPCOMING_WINDOW_DAYS = 3
    AUTOMATION_TODAY_TEMPLATE = "recharge_today1"
    AUTOMATION_EXPIRED_TEMPLATE = "pack_expiry_alert"
    AUTOMATION_UPCOMING_TEMPLATE = "expiry_to_date"


# ------------------------------------------------------------ phone handling

@pytest.mark.parametrize("raw,expected", [
    ("9876543210", "919876543210"),
    ("+91 98765-43210", "919876543210"),
    ("09876543210", "919876543210"),
    ("919876543210", "919876543210"),
    ("  9876543210  ", "919876543210"),
])
def test_normalize_phone_valid(raw, expected):
    assert normalize_phone(raw) == expected


@pytest.mark.parametrize("raw", [None, "", "   ", "abc", "12345", "98765abc10", "1234567890123456"])
def test_normalize_phone_rejects_bad_input(raw):
    assert normalize_phone(raw) == ""


# ---------------------------------------------------------- template params

def test_params_recharge_today():
    record = {"customer_name": "Asha", "plan_name": "Countrylink_500GB_50Mbps_therafter10Mbps_FUP",
              "expiry_date": date(2026, 1, 5)}
    assert build_template_params(record, "recharge_today1") == ["Asha", "500GB 50Mbps"]


def test_params_expiry_to_date_has_no_name():
    record = {"customer_name": "Asha", "plan_name": "Countrylink_20Mbps_UL",
              "expiry_date": datetime(2026, 1, 5, 10, 30)}
    assert build_template_params(record, "expiry_to_date") == ["Unlimited 20Mbps", "2026-01-05"]


def test_params_pack_expiry_alert_order():
    record = {"customer_name": "Asha", "plan_name": "Countrylink_300GB_50Mbps_therafter10Mbps_FUP",
              "expiry_date": "2026-01-05"}
    assert build_template_params(record, "pack_expiry_alert") == ["Asha", "300GB 50Mbps", "2026-01-05"]


def test_params_missing_name_falls_back():
    record = {"customer_name": None, "plan_name": "", "expiry_date": None}
    assert build_template_params(record, "recharge_today1")[0] == "Customer"


# ------------------------------------------------------- target selection SQL

def test_today_bucket_uses_exact_date():
    cursor = FakeCursor()
    today = date(2026, 1, 7)
    _select_targets(cursor, "today", FakeConfig(), today, 25)

    sql, params = cursor.queries[0]
    assert "r.expiry_date = %s" in sql
    assert params == [today, 25]


def test_expired_bucket_looks_back_configured_days():
    cursor = FakeCursor()
    today = date(2026, 1, 7)
    _select_targets(cursor, "expired", FakeConfig(), today, 100)

    sql, params = cursor.queries[0]
    assert "r.expiry_date < %s AND r.expiry_date >= %s" in sql
    assert params == [today, date(2026, 1, 4), 100]


def test_upcoming_bucket_looks_ahead_configured_days():
    cursor = FakeCursor()
    today = date(2026, 1, 7)
    _select_targets(cursor, "upcoming", FakeConfig(), today, 100)

    sql, params = cursor.queries[0]
    assert "r.expiry_date > %s AND r.expiry_date <= %s" in sql
    assert params == [today, date(2026, 1, 10), 100]


def test_target_params_rejects_unknown_bucket():
    with pytest.raises(ValueError):
        _target_params("bogus", FakeConfig(), date(2026, 1, 7))


def test_every_job_bucket_is_selectable():
    today = date(2026, 1, 7)
    for job, specs in automation.JOB_SPECS.items():
        for spec in specs:
            params = _target_params(spec["key"], FakeConfig(), today)
            assert params[0] == today, job


# -------------------------------------------------------------- idempotency

def test_dispatch_is_unique_per_slot_and_mobile():
    """Two records with the same number in one slot must not send twice."""
    ddl = " ".join(database.AUTOMATION_DISPATCH_TABLE.split())
    assert "UNIQUE KEY unique_dispatch (run_date, slot, template_name, mobile)" in ddl


def test_runs_are_unique_per_day_and_job():
    ddl = " ".join(database.AUTOMATION_RUNS_TABLE.split())
    assert "UNIQUE KEY unique_run (run_date, job_name)" in ddl


def test_job_specs_cover_expected_buckets():
    assert [s["key"] for s in automation.JOB_SPECS["today-am"]] == ["today"]
    assert [s["key"] for s in automation.JOB_SPECS["today-pm"]] == ["today"]
    assert [s["key"] for s in automation.JOB_SPECS["daily"]] == ["expired", "upcoming"]

    # Morning and evening must use different slots, otherwise the slot claim
    # would silently block the second daily send.
    am_slot = automation.JOB_SPECS["today-am"][0]["slot"]
    pm_slot = automation.JOB_SPECS["today-pm"][0]["slot"]
    assert am_slot != pm_slot


# ------------------------------------------- dedupe across phone formats

class LogFakeCursor:
    """Answers the dedupe COUNT by matching the last 10 digits, like MySQL."""

    def __init__(self, logged_mobiles):
        self.logged_mobiles = logged_mobiles
        self.queries = []
        self._row = None

    def execute(self, sql, params=None):
        self.queries.append((" ".join(sql.split()), params))
        core = params[0]
        matches = sum(
            1 for mobile in self.logged_mobiles
            if "".join(ch for ch in mobile if ch.isdigit())[-10:] == core
        )
        self._row = {"cnt": matches}

    def fetchone(self):
        return self._row


@contextlib.contextmanager
def _fake_db(cursor):
    yield cursor


def _with_logs(monkeypatch, logged_mobiles):
    cursor = LogFakeCursor(logged_mobiles)
    monkeypatch.setattr(
        database, "get_db_cursor",
        lambda config, dictionary=True: _fake_db(cursor),
    )
    return cursor


def test_manual_send_is_deduped_against_cron_phone_format(monkeypatch):
    """A dashboard send logs 10 digits; the cron checks 91XXXXXXXXXX."""
    cursor = _with_logs(monkeypatch, ["9876543210"])

    assert automation._already_sent_recently(
        None, "919876543210", "recharge_today1", 6) is True

    sql, params = cursor.queries[0]
    assert params[0] == "9876543210"
    assert "RIGHT(" in sql and "REPLACE(" in sql


def test_formatted_manual_send_is_also_deduped(monkeypatch):
    _with_logs(monkeypatch, ["+91 98765-43210"])

    assert automation._already_sent_recently(
        None, "919876543210", "pack_expiry_alert", 6) is True


def test_dedupe_ignores_other_customers(monkeypatch):
    _with_logs(monkeypatch, ["9123456789"])

    assert automation._already_sent_recently(
        None, "919876543210", "recharge_today1", 6) is False


def test_dedupe_without_usable_phone_never_matches(monkeypatch):
    cursor = _with_logs(monkeypatch, ["9876543210"])

    assert automation._already_sent_recently(None, "", "recharge_today1", 6) is False
    assert cursor.queries == []
