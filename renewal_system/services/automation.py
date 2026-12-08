"""Automated daily WhatsApp renewal reminders.

This module is driven from an external cron job (see ``cron_automation.sh``
and ``send_automated.py``). It deliberately contains no background threads or
in-process schedulers: the app runs under Passenger/cPanel, where worker
processes are started and stopped at will, so threads would either duplicate
or die silently.

Buckets are selected by ``expiry_date`` in SQL rather than by the stored
``category`` column, so a stale sync can never send the wrong template:

    expiry_date = today                        -> recharge_today1  (twice a day)
    expiry_date in [today - lookback, today)   -> pack_expiry_alert (once a day)
    expiry_date in (today, today + window]     -> expiry_to_date    (once a day)

Idempotency is two-layered:

1. ``automation_runs`` has UNIQUE (run_date, job_name) so a job runs at most
   once per day (a failed run may be retried).
2. ``automation_dispatch`` has UNIQUE (run_date, slot, template_name, mobile)
   and rows are claimed with INSERT IGNORE *before* the API call, so a
   restart, an overlapping cron or a double-loaded worker cannot send twice.

The existing ``whatsapp_campaign_logs`` table keeps recording every send, so
webhook delivery/read tracking continues to work unchanged.
"""

import logging
import os
import time
from datetime import date, datetime, timedelta

from renewal_system.services.whatsapp import WhatsAppService, WhatsAppError

logger = logging.getLogger(__name__)

# Operator name recorded on WhatsApp logs sent by the cron job.
AUTOMATION_OPERATOR = "automation"

JOB_TODAY_AM = "today-am"
JOB_TODAY_PM = "today-pm"
JOB_DAILY = "daily"
ALL_JOBS = (JOB_TODAY_AM, JOB_TODAY_PM, JOB_DAILY)

# Job -> list of buckets to process.
# key:      selector used by _select_targets
# slot:     idempotency slot for automation_dispatch
# template_attr: Config attribute holding the template name
JOB_SPECS = {
    JOB_TODAY_AM: [
        {"key": "today", "slot": "am", "template_attr": "AUTOMATION_TODAY_TEMPLATE"},
    ],
    JOB_TODAY_PM: [
        {"key": "today", "slot": "pm", "template_attr": "AUTOMATION_TODAY_TEMPLATE"},
    ],
    JOB_DAILY: [
        {"key": "expired", "slot": "expired", "template_attr": "AUTOMATION_EXPIRED_TEMPLATE"},
        {"key": "upcoming", "slot": "upcoming", "template_attr": "AUTOMATION_UPCOMING_TEMPLATE"},
    ],
}

# IST send window per job, as (hour, minute) pairs.
#
# Cron fires on the host clock, which here is America/New_York (UTC-5/-4) and
# observes DST, while IST is a fixed UTC+5:30. A fixed cron hour therefore
# drifts by an hour for most of the year, so each job is triggered twice and
# only the run landing inside this IST window actually sends.
JOB_WINDOWS = {
    JOB_TODAY_AM: ((8, 45), (9, 45)),    # 09:00 IST
    JOB_TODAY_PM: ((17, 45), (18, 45)),  # 18:00 IST
    JOB_DAILY: ((9, 45), (10, 45)),      # 10:00 IST
}


# Placeholder order per template: {{1}}, {{2}}, {{3}} ...
TEMPLATE_PARAMS = {
    "recharge_today": ("customer_name", "plan"),
    "recharge_today1": ("customer_name", "plan"),
    "expiry_to_date": ("plan", "expiry"),
    "pack_expiry_alert": ("customer_name", "plan", "expiry"),
    "recharge_reminder": ("customer_name", "plan", "expiry"),
}


def _ist_now() -> datetime:
    """Current IST wall-clock time, whatever TZ the caller's process has."""
    try:
        from zoneinfo import ZoneInfo

        name = os.environ.get("AUTOMATION_TIMEZONE") or "Asia/Kolkata"
        return datetime.now(ZoneInfo(name)).replace(tzinfo=None)
    except Exception:  # pragma: no cover - tzdata unavailable
        return datetime.now()


def in_job_window(job_name: str, moment: datetime = None) -> bool:
    """True when ``moment`` (IST wall clock) is inside the job's send window.

    Used by the cron wrapper (``AUTOMATION_WINDOW_GUARD=1``) so the trigger
    that lands an hour off during DST is skipped instead of sending early.
    """
    window = JOB_WINDOWS.get(job_name)
    if window is None:
        return True
    moment = moment or _ist_now()
    minutes = moment.hour * 60 + moment.minute
    (start_h, start_m), (end_h, end_m) = window
    return start_h * 60 + start_m <= minutes <= end_h * 60 + end_m


# ============================================================
# Helpers shared with the dashboard API
# ============================================================

def normalize_phone(mobile) -> str:
    """Return a WhatsApp-ready number, or "" when the input is unusable.

    Accepts 10-digit Indian numbers (adds 91), numbers that already carry a
    country code, and numbers with spaces / dashes / a leading '+'. Anything
    that is not all digits after cleaning is rejected instead of being sent
    blindly to the API.
    """
    if mobile is None:
        return ""

    clean = str(mobile).strip().replace(" ", "").replace("-", "").replace("+", "")

    # Local trunk prefix, e.g. 09876543210
    if len(clean) == 11 and clean.startswith("0") and clean.isdigit():
        clean = clean[1:]

    if not clean.isdigit():
        return ""

    if len(clean) == 10:
        return f"91{clean}"

    # 11-15 digits: assume a country code is already present.
    if 11 <= len(clean) <= 15:
        return clean

    return ""


def _format_expiry(value) -> str:
    """Render an expiry date for a template parameter."""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")
    return str(value)[:10]


# Readable text for the inbox bubble, mirroring what each template says.
REMINDER_TEXT_TEMPLATES = {
    "recharge_today1": (
        "Hi {customer_name}, your {plan} plan expires today. "
        "Please recharge to keep your connection active."
    ),
    "recharge_today": (
        "Hi {customer_name}, your {plan} plan expires today. "
        "Please recharge to keep your connection active."
    ),
    "pack_expiry_alert": (
        "Hi {customer_name}, your {plan} plan expired on {expiry}. "
        "Please recharge to restore your services."
    ),
    "expiry_to_date": (
        "Hi, your {plan} plan is expiring on {expiry}. "
        "Please recharge to avoid interruption."
    ),
    "recharge_reminder": (
        "Hi {customer_name}, your {plan} plan is expiring on {expiry}. "
        "Please recharge to avoid interruption."
    ),
}


def render_reminder_text(record, template_name: str) -> str:
    """Human-readable version of the reminder, shown in the inbox chat."""
    template = REMINDER_TEXT_TEMPLATES.get(template_name)
    if not template:
        template = "Hi {customer_name}, this is a reminder about your {plan} plan."

    values = {
        "customer_name": (record.get("customer_name") or "").strip() or "Customer",
        "plan": WhatsAppService.format_plan_name(record.get("plan_name") or "")
                or "internet",
        "expiry": _format_expiry(record.get("expiry_date")) or "today",
    }
    return template.format(**values)


def build_template_params(record, template_name: str) -> list:
    """Build template parameters in the order the template expects them.

    Shared by the automation jobs and the dashboard send endpoints so the
    placeholder order lives in exactly one place.
    """
    order = TEMPLATE_PARAMS.get(template_name)
    if not order:
        # Unknown template: fall back to the same shape used before.
        order = ("customer_name", "plan")

    plan = WhatsAppService.format_plan_name(record.get("plan_name") or "")
    name = (record.get("customer_name") or "").strip() or "Customer"
    expiry = _format_expiry(record.get("expiry_date"))

    values = {
        "customer_name": name,
        "plan": plan,
        "expiry": expiry,
    }
    return [values[token] for token in order]


# ============================================================
# Target selection
# ============================================================

_TARGET_CONDITIONS = {
    "today": "r.expiry_date = %s",
    "expired": "r.expiry_date < %s AND r.expiry_date >= %s",
    "upcoming": "r.expiry_date > %s AND r.expiry_date <= %s",
}


def _target_params(key: str, config, run_day: date) -> list:
    if key == "today":
        return [run_day]
    if key == "expired":
        return [run_day, run_day - timedelta(days=max(0, config.EXPIRED_LOOKBACK_DAYS))]
    if key == "upcoming":
        return [run_day, run_day + timedelta(days=max(0, config.UPCOMING_WINDOW_DAYS))]
    raise ValueError(f"Unknown automation bucket: {key}")


def _select_targets(cursor, key: str, config, run_day: date, batch_limit: int):
    """Fetch the renewal records for one bucket."""
    where = _TARGET_CONDITIONS[key]
    params = _target_params(key, config, run_day)
    cursor.execute(
        f"""
        SELECT r.id, r.account_id, r.customer_name, r.mobile,
               r.plan_name, r.expiry_date
        FROM renewal_records r
        WHERE {where}
          AND r.mobile IS NOT NULL
          AND r.mobile <> ''
        ORDER BY r.expiry_date ASC, r.id ASC
        LIMIT %s
        """,
        params + [int(batch_limit)],
    )
    return cursor.fetchall()


# ============================================================
# Idempotency / bookkeeping
# ============================================================

def _start_run(config, job_name: str, run_day: date) -> str:
    """Claim today's run for this job.

    Returns "running" when this process owns the run, otherwise the existing
    state ("running", "completed", ...) which the caller should treat as a
    skip.
    """
    from renewal_system.models.database import get_db_cursor

    with get_db_cursor(config) as cursor:
        cursor.execute(
            "INSERT IGNORE INTO automation_runs (run_date, job_name, status) "
            "VALUES (%s, %s, 'running')",
            (run_day, job_name),
        )
        if cursor.rowcount == 1:
            return "running"

        cursor.execute(
            "SELECT status FROM automation_runs WHERE run_date = %s AND job_name = %s",
            (run_day, job_name),
        )
        row = cursor.fetchone()
        status = (row or {}).get("status") or "unknown"

        # A failed run may be retried later the same day.
        if status == "failed":
            cursor.execute(
                "UPDATE automation_runs "
                "SET status = 'running', started_at = CURRENT_TIMESTAMP, "
                "    finished_at = NULL, error_message = NULL "
                "WHERE run_date = %s AND job_name = %s",
                (run_day, job_name),
            )
            return "running"

        return status


def _finish_run(config, job_name: str, run_day: date, status: str,
                totals: dict, error_message: str = None):
    from renewal_system.models.database import get_db_cursor

    with get_db_cursor(config) as cursor:
        cursor.execute(
            "UPDATE automation_runs "
            "SET status = %s, targets = %s, sent = %s, failed = %s, skipped = %s, "
            "    error_message = %s, finished_at = CURRENT_TIMESTAMP "
            "WHERE run_date = %s AND job_name = %s",
            (
                status,
                totals.get("targets", 0),
                totals.get("sent", 0),
                totals.get("failed", 0),
                totals.get("skipped", 0),
                error_message,
                run_day,
                job_name,
            ),
        )


def _phone_core(mobile) -> str:
    """Last 10 digits of a phone number, the format the inbox/logs agree on."""
    digits = "".join(ch for ch in str(mobile or "") if ch.isdigit())
    return digits[-10:] if len(digits) >= 10 else digits


def _recent_senders(config, template_name: str, hours: int) -> set:
    """10-digit numbers that already received this template recently.

    One indexed lookup per bucket — ``template_name``, ``status`` and
    ``sent_at`` are all indexed on ``whatsapp_campaign_logs`` — instead of a
    formatting-function scan of the whole log table for every customer.

    Covers manual sends made from the dashboard as well as earlier cron runs,
    so enabling automation cannot double-message someone an operator just
    messaged.

    Manual sends log the raw mobile stored on the renewal record (usually
    10 digits) while the cron logs the ``91``-prefixed form handed to the API,
    and older rows may carry ``+``/spaces/dashes. Matching happens here on the
    last 10 digits so all of those forms dedupe against each other.

    The window is evaluated by MySQL (``NOW() - INTERVAL %s HOUR``) on purpose:
    the CLI runs in IST while the MySQL session clock is the server's own zone
    (EST on cPanel), so a Python datetime compared against ``sent_at`` lands
    hours away from the column and the guard silently never matches.
    """
    from renewal_system.models.database import get_db_cursor

    window = max(1, int(hours))
    with get_db_cursor(config) as cursor:
        cursor.execute(
            """
            SELECT DISTINCT mobile FROM whatsapp_campaign_logs
            WHERE template_name = %s
              AND status = 'sent'
              AND sent_at > NOW() - INTERVAL %s HOUR
            """,
            (template_name, window),
        )
        rows = cursor.fetchall()

    return {core for core in (_phone_core(row.get("mobile")) for row in rows) if core}


def _already_sent_recently(mobile, recent_senders: set) -> bool:
    """True when this customer is in the preloaded recent-sender set."""
    core = _phone_core(mobile)
    return bool(core) and core in recent_senders


def _claim_dispatch(config, run_day: date, slot: str, template_name: str,
                    record, mobile: str) -> int:
    """Reserve one send. Returns the dispatch row id, or 0 if already taken."""
    from renewal_system.models.database import get_db_cursor

    with get_db_cursor(config) as cursor:
        cursor.execute(
            """
            INSERT IGNORE INTO automation_dispatch
                (run_date, slot, template_name, renewal_id, account_id, mobile)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (
                run_day,
                slot,
                template_name,
                record.get("id"),
                record.get("account_id"),
                mobile,
            ),
        )
        if cursor.rowcount != 1:
            return 0
        return cursor.lastrowid


def _mark_dispatch(config, dispatch_id: int, status: str,
                   message_id: str = None, error_message: str = None):
    from renewal_system.models.database import get_db_cursor

    with get_db_cursor(config) as cursor:
        cursor.execute(
            "UPDATE automation_dispatch SET status = %s, whatsapp_message_id = %s, "
            "error_message = %s WHERE id = %s",
            (status, message_id, error_message, dispatch_id),
        )


def _sent_today(config, run_day: date) -> int:
    from renewal_system.models.database import get_db_cursor

    with get_db_cursor(config) as cursor:
        cursor.execute(
            "SELECT COUNT(*) AS cnt FROM automation_dispatch "
            "WHERE run_date = %s AND status = 'sent'",
            (run_day,),
        )
        row = cursor.fetchone()
    return int(row["cnt"]) if row else 0


# ============================================================
# Job runner
# ============================================================

def _skip(bucket: dict, reason: str):
    """Count a skipped record and remember why, for the run summary."""
    bucket["skipped"] += 1
    reasons = bucket.setdefault("skip_reasons", {})
    reasons[reason] = reasons.get(reason, 0) + 1


def _mirror_to_inbox(config, record, template_name: str, wamid: str) -> bool:
    """Show the just-sent reminder in the shared WhatsApp inbox.

    Best effort: a failure here must never undo a successful WhatsApp send, so
    errors are logged and swallowed.
    """
    if not getattr(config, "INBOX_SYNC_ENABLED", True):
        return False

    from renewal_system.services.inbox import record_outbound_reminder

    try:
        result = record_outbound_reminder(
            config,
            record.get("mobile"),
            record.get("customer_name"),
            render_reminder_text(record, template_name),
            whatsapp_message_id=wamid,
        )
    except Exception as exc:  # noqa: BLE001 - inbox must not break sending
        logger.error("Inbox mirror failed for renewal %s: %s",
                     record.get("id"), exc, exc_info=True)
        return False

    logger.info(
        "Inbox mirror: renewal_id=%s conversation_id=%s whatsapp_message_id=%s status=%s",
        record.get("id"), result.get("conversation_id"),
        result.get("whatsapp_message_id"), result.get("status"),
    )
    return result.get("status") == "sent"


def run_job(config, job_name: str, dry_run: bool = False, limit: int = None) -> dict:
    """Run one automation job.

    Args:
        config: Application config.
        job_name: One of ALL_JOBS.
        dry_run: Select and count targets but never claim or send.
        limit: Override AUTOMATION_BATCH_LIMIT for this run.

    Returns:
        A JSON-serialisable report dict.
    """
    from renewal_system.models.database import get_db_cursor

    if job_name not in JOB_SPECS:
        raise ValueError(f"Unknown job '{job_name}'. Use one of: {', '.join(ALL_JOBS)}")

    # Everything below lands in the dedicated feature log (logs/automation.log).
    try:
        from renewal_system.utils.automation_log import setup_automation_logging
        setup_automation_logging()
    except Exception as exc:  # noqa: BLE001 - logging must never block sending
        logger.warning("Automation log file unavailable: %s", exc)

    run_day = date.today()
    report = {
        "job": job_name,
        "run_date": run_day.isoformat(),
        "dry_run": dry_run,
        "buckets": [],
        "targets": 0,
        "sent": 0,
        "failed": 0,
        "skipped": 0,
        "would_send": 0,
        "capped": False,
        "errors": [],
        "inbox_written": 0,
    }

    if not dry_run:
        state = _start_run(config, job_name, run_day)
        if state != "running":
            logger.info("Job %s for %s already %s - skipping", job_name, run_day, state)
            report["skipped"] = 1
            report["reason"] = f"already {state} for {report['run_date']}"
            return report

    wa_service = WhatsAppService(config)
    batch_limit = int(limit) if limit else int(config.AUTOMATION_BATCH_LIMIT)

    remaining = int(config.AUTOMATION_DAILY_CAP) - (0 if dry_run else _sent_today(config, run_day))
    if remaining <= 0:
        report["capped"] = True
        remaining = 0

    started_at = time.monotonic()
    logger.info(
        "RUN START job=%s dry_run=%s date=%s tz=%s enabled=%s "
        "templates=%s lookback=%dd window=%dd dedupe=%dh cap=%d batch=%d "
        "remaining_today=%d inbox_sync=%s",
        job_name,
        dry_run,
        run_day,
        os.environ.get("TZ") or getattr(config, "AUTOMATION_TIMEZONE", ""),
        getattr(config, "AUTOMATION_ENABLED", None),
        ",".join(
            f"{spec['key']}={getattr(config, spec['template_attr'])}"
            for spec in JOB_SPECS[job_name]
        ),
        int(getattr(config, "EXPIRED_LOOKBACK_DAYS", 0)),
        int(getattr(config, "UPCOMING_WINDOW_DAYS", 0)),
        int(getattr(config, "AUTO_DEDUPE_HOURS", 0)),
        int(getattr(config, "AUTOMATION_DAILY_CAP", 0)),
        batch_limit,
        remaining,
        getattr(config, "INBOX_SYNC_ENABLED", True),
    )

    aborted_error = None

    try:
        for spec in JOB_SPECS[job_name]:
            key = spec["key"]
            slot = spec["slot"]
            template_name = getattr(config, spec["template_attr"])
            bucket = {
                "key": key,
                "slot": slot,
                "template": template_name,
                "targets": 0,
                "sent": 0,
                "failed": 0,
                "skipped": 0,
                "would_send": 0,
                "skip_reasons": {},
            }

            with get_db_cursor(config) as cursor:
                records = _select_targets(cursor, key, config, run_day, batch_limit)

            window = _target_params(key, config, run_day)
            bucket["targets"] = len(records)
            report["targets"] += len(records)
            logger.info(
                "Bucket %s: template=%s window=%s..%s targets=%d",
                key, template_name, window[0], window[-1], len(records),
            )
            recent_senders = _recent_senders(
                config, template_name, config.AUTO_DEDUPE_HOURS)
            logger.info(
                "Bucket %s: dedupe window %dh already covered %d numbers",
                key, config.AUTO_DEDUPE_HOURS, len(recent_senders),
            )
            if dry_run:
                logger.info("Bucket %s: dry run - no claims, no sends", key)

            for record in records:
                if report["capped"] or remaining <= 0:
                    if not report["capped"]:
                        logger.warning(
                            "Daily cap %s reached for %s - remaining records skipped",
                            getattr(config, "AUTOMATION_DAILY_CAP", "?"), run_day,
                        )
                    report["capped"] = True
                    _skip(bucket, "daily_cap")
                    continue

                mobile = normalize_phone(record.get("mobile"))
                if not mobile:
                    _skip(bucket, "invalid_phone")
                    logger.warning("Skipping renewal %s: unusable mobile %r",
                                   record.get("id"), record.get("mobile"))
                    continue

                if _already_sent_recently(mobile, recent_senders):
                    _skip(bucket, "recently_sent")
                    logger.info("Skipping %s: %s already sent within %dh",
                                mobile, template_name, config.AUTO_DEDUPE_HOURS)
                    continue

                params = build_template_params(record, template_name)

                if dry_run:
                    bucket["would_send"] += 1
                    remaining -= 1
                    logger.info(
                        "Dry run: would send renewal_id=%s phone=%s template=%s params=%s",
                        record.get("id"), mobile, template_name, params,
                    )
                    continue

                dispatch_id = _claim_dispatch(config, run_day, slot, template_name,
                                              record, mobile)
                if not dispatch_id:
                    _skip(bucket, "already_dispatched")
                    logger.info("Skipping %s: already dispatched for slot %s", mobile, slot)
                    continue

                try:
                    result = wa_service.send_template(
                        mobile,
                        template_name,
                        params,
                        record["id"],
                        operator_name=AUTOMATION_OPERATOR,
                        skip_duplicate_check=True,
                    )
                except WhatsAppError as exc:
                    _mark_dispatch(config, dispatch_id, "failed", error_message=str(exc))
                    bucket["failed"] += 1
                    report["failed"] += 1
                    remaining -= 1
                    if len(report["errors"]) < 50:
                        report["errors"].append({
                            "renewal_id": record.get("id"),
                            "mobile": mobile,
                            "template": template_name,
                            "error": str(exc),
                        })
                    logger.warning("Send failed for %s (%s): %s",
                                   mobile, template_name, exc)
                else:
                    message_id = (result or {}).get("message_id")
                    _mark_dispatch(config, dispatch_id, "sent", message_id=message_id)
                    bucket["sent"] += 1
                    report["sent"] += 1
                    remaining -= 1
                    logger.info(
                        "SENT renewal_id=%s phone=%s template=%s wamid=%s slot=%s",
                        record.get("id"), mobile, template_name, message_id, slot,
                    )
                    if _mirror_to_inbox(config, record, template_name, message_id):
                        report["inbox_written"] += 1

                delay = float(config.AUTOMATION_SEND_DELAY_SECONDS or 0)
                if delay > 0:
                    time.sleep(delay)

            logger.info(
                "Bucket %s summary: targets=%d sent=%d failed=%d skipped=%d "
                "would_send=%d reasons=%s",
                key, bucket["targets"], bucket["sent"], bucket["failed"],
                bucket["skipped"], bucket["would_send"],
                bucket["skip_reasons"] or "none",
            )

            report["buckets"].append(bucket)
            report["skipped"] += bucket["skipped"]
            report["would_send"] += bucket["would_send"]

    except Exception as exc:  # noqa: BLE001 - report and record the failure
        aborted_error = f"{type(exc).__name__}: {exc}"
        logger.error("Job %s aborted: %s", job_name, aborted_error, exc_info=True)

    if not dry_run:
        status = "failed" if aborted_error else "completed"
        _finish_run(config, job_name, run_day, status, report, aborted_error)
        if aborted_error:
            report["errors"].append({"error": aborted_error})

    elapsed = time.monotonic() - started_at
    logger.info(
        "RUN END job=%s status=%s date=%s targets=%d sent=%d failed=%d "
        "skipped=%d would_send=%d inbox_written=%d capped=%s errors=%d "
        "elapsed=%.1fs",
        job_name, "aborted" if aborted_error else "ok", run_day,
        report["targets"], report["sent"], report["failed"], report["skipped"],
        report["would_send"], report["inbox_written"], report["capped"],
        len(report["errors"]), elapsed,
    )
    return report
