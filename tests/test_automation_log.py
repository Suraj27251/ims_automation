"""Tests for the dedicated automation-feature log file."""

import logging

import pytest

from renewal_system.utils import automation_log


@pytest.fixture
def log_file(tmp_path, monkeypatch):
    path = tmp_path / "logs" / "automation.log"
    monkeypatch.setenv("AUTOMATION_LOG_FILE", str(path))
    automation_log.reset_automation_logging()
    yield path
    automation_log.reset_automation_logging()


def _flush():
    for handler in logging.getLogger().handlers:
        handler.flush()


def test_log_file_is_created_with_all_feature_events(log_file):
    path = automation_log.setup_automation_logging()
    assert path == str(log_file)
    assert log_file.exists()

    logging.getLogger("renewal_system.services.automation").info("RUN START job=daily")
    logging.getLogger("renewal_system.services.inbox").info(
        "Inbox reminder written: conversation_id=42 message_id=7")
    logging.getLogger("renewal_system.models.database").error("pool error")
    logging.getLogger("send_automated").info("Automation reminders starting")
    _flush()

    text = log_file.read_text()
    assert "Automation log file ready" in text
    assert "RUN START job=daily" in text
    assert "conversation_id=42" in text
    assert "pool error" in text
    assert "Automation reminders starting" in text
    # Line format: timestamp | LEVEL | logger | message
    assert "| INFO     | renewal_system.services.automation | RUN START" in text


def test_unrelated_loggers_are_not_captured(log_file):
    automation_log.setup_automation_logging()

    logging.getLogger("werkzeug").error("http noise")
    logging.getLogger("some.other.app").error("other noise")
    _flush()

    text = log_file.read_text()
    assert "http noise" not in text
    assert "other noise" not in text


def test_setup_is_idempotent(log_file):
    first = automation_log.setup_automation_logging()
    before = len(logging.getLogger().handlers)
    second = automation_log.setup_automation_logging()

    assert first == second
    assert len(logging.getLogger().handlers) == before


def test_reset_detaches_handler(log_file):
    automation_log.setup_automation_logging()
    assert automation_log._installed_handler is not None

    automation_log.reset_automation_logging()

    assert automation_log._installed_handler is None


def test_log_path_env_override(tmp_path, monkeypatch):
    target = tmp_path / "custom" / "reminders.log"
    monkeypatch.setenv("AUTOMATION_LOG_FILE", str(target))
    assert automation_log.log_path() == str(target)
