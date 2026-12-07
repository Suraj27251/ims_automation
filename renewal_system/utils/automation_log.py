"""Dedicated rotating log file for the automated-reminder feature.

Everything this feature does — job start/stop, target selection, every
skip reason, every WhatsApp send, every inbox mirror and every failure with
traceback — is written to one file so the whole feature can be audited
without grepping the app log:

    logs/automation.log        (rotated at 2 MB, 5 backups by default)

Only loggers belonging to the feature are captured:

    send_automated                      CLI entry point
    renewal_system.services.automation   job runner / send decisions
    renewal_system.services.inbox        inbox mirror writes
    renewal_system.models.database       DB errors during a run

Configure with:

    AUTOMATION_LOG_FILE        full path (default <project>/logs/automation.log)
    AUTOMATION_LOG_MAX_BYTES   rotation size (default 2097152)
    AUTOMATION_LOG_BACKUPS     rotated files kept (default 5)
"""

import logging
import os
from logging.handlers import RotatingFileHandler

LOG_FORMAT = "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEFAULT_LOG_PATH = os.path.join(PROJECT_DIR, "logs", "automation.log")

# Logger names whose records belong in the feature log.
FEATURE_LOGGERS = (
    "automation",
    "send_automated",
    "renewal_system.services.automation",
    "renewal_system.services.inbox",
    "renewal_system.models.database",
)

_installed_handler = None


class FeatureFilter(logging.Filter):
    """Allow only the automation feature's own log records."""

    def filter(self, record):
        if record.name.endswith("automation_log"):
            return False
        return any(
            record.name == prefix or record.name.startswith(prefix + ".")
            for prefix in FEATURE_LOGGERS
        )


def _int_env(name, default):
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def log_path() -> str:
    return os.environ.get("AUTOMATION_LOG_FILE") or DEFAULT_LOG_PATH


def setup_automation_logging(level=logging.INFO) -> str:
    """Attach the dedicated file handler once; safe to call repeatedly.

    Returns the log file path. Raises only if the file cannot be opened, so
    callers can log a warning and continue sending.
    """
    global _installed_handler

    path = log_path()
    if _installed_handler is not None:
        return path

    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)

    handler = RotatingFileHandler(
        path,
        maxBytes=_int_env("AUTOMATION_LOG_MAX_BYTES", 2 * 1024 * 1024),
        backupCount=_int_env("AUTOMATION_LOG_BACKUPS", 5),
        encoding="utf-8",
    )
    handler.setLevel(level)
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    handler.addFilter(FeatureFilter())

    root = logging.getLogger()
    if root.level == logging.NOTSET or root.level > level:
        root.setLevel(level)
    root.addHandler(handler)
    _installed_handler = handler

    logging.getLogger("automation").info("Automation log file ready: %s", path)
    return path


def reset_automation_logging():
    """Detach and close the handler (used by tests)."""
    global _installed_handler
    if _installed_handler is None:
        return
    logging.getLogger().removeHandler(_installed_handler)
    _installed_handler.close()
    _installed_handler = None
