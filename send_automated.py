"""CLI entry point for automated daily renewal reminders.

Called from cron via ``cron_automation.sh``. Can also be run by hand:

    python send_automated.py --job today-am --dry-run
    python send_automated.py --job daily --limit 3
    python send_automated.py --job today-pm

Exit codes:
    0  job ran (individual send failures are reported in the JSON output)
    1  job aborted
    2  bad usage / automation disabled
    3  another instance is already running
"""

import argparse
import json
import logging
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

LOCK_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "logs", "automation.lock")


def _configure_timezone():
    """Make date.today() follow AUTOMATION_TIMEZONE, not the server clock."""
    timezone_name = os.environ.get("AUTOMATION_TIMEZONE") or "Asia/Kolkata"
    os.environ["TZ"] = timezone_name
    try:
        time.tzset()
    except AttributeError:  # pragma: no cover - non-Unix
        pass


def _acquire_lock():
    """Non-blocking exclusive lock so overlapping cron runs cannot collide."""
    import fcntl

    os.makedirs(os.path.dirname(LOCK_FILE), exist_ok=True)
    handle = open(LOCK_FILE, "w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Send automated WhatsApp renewal reminders.")
    parser.add_argument(
        "--job", required=True,
        choices=["today-am", "today-pm", "daily", "all"],
        help="Which reminder job to run (all = every job, for dry runs).")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Select targets and report what would be sent, without sending.")
    parser.add_argument(
        "--limit", type=int, default=None,
        help="Process at most N records per bucket (overrides AUTOMATION_BATCH_LIMIT).")
    args = parser.parse_args(argv)

    from dotenv import load_dotenv
    load_dotenv(override=False)
    _configure_timezone()

    # Dedicated feature log: logs/automation.log (stdout keeps the cron copy).
    try:
        from renewal_system.utils.automation_log import setup_automation_logging
        setup_automation_logging()
    except Exception as exc:  # noqa: BLE001
        print(f"WARNING: automation log file unavailable: {exc}", file=sys.stderr)

    from renewal_system.config import config
    from renewal_system.models.database import init_automation_tables
    from renewal_system.services.automation import ALL_JOBS, run_job

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )
    logger = logging.getLogger("send_automated")

    jobs = list(ALL_JOBS) if args.job == "all" else [args.job]

    logger.info("=" * 50)
    logger.info("Automated reminders starting: job=%s dry_run=%s tz=%s",
                args.job, args.dry_run, os.environ.get("TZ"))
    logger.info("=" * 50)

    if not config.AUTOMATION_ENABLED and not args.dry_run:
        logger.error("AUTOMATION_ENABLED is false - refusing to send. "
                     "Set AUTOMATION_ENABLED=true in .env to enable.")
        return 2

    # Cron fires on the host clock (America/New_York here, which observes DST)
    # while the schedule must land at 09:00 / 18:00 / 10:00 IST. The wrapper
    # triggers each job twice and sets this guard, so only the trigger inside
    # the job's IST window sends.
    if os.environ.get("AUTOMATION_WINDOW_GUARD") == "1" and not args.dry_run:
        from renewal_system.services.automation import in_job_window
        if not in_job_window(args.job):
            logger.info("Outside the %s IST send window (now %s IST) - "
                        "skipping this trigger.", args.job, time.strftime("%H:%M"))
            return 0

    lock_handle = None
    if not args.dry_run:
        lock_handle = _acquire_lock()
        if lock_handle is None:
            logger.warning("Another automation run holds %s - exiting.", LOCK_FILE)
            return 3

    try:
        init_automation_tables(config)
        reports = [run_job(config, job, dry_run=args.dry_run, limit=args.limit)
                   for job in jobs]
    except Exception as exc:  # noqa: BLE001
        logger.error("Automation run failed: %s", exc, exc_info=True)
        return 1
    finally:
        if lock_handle is not None:
            try:
                import fcntl
                fcntl.flock(lock_handle, fcntl.LOCK_UN)
            finally:
                lock_handle.close()

    print(json.dumps(reports, indent=2, default=str))

    failed = sum(r.get("failed", 0) for r in reports)
    aborted = any(r.get("errors") for r in reports) and all(
        r.get("targets", 0) == 0 and r.get("errors") for r in reports)
    if aborted:
        return 1
    if failed:
        logger.warning("%d send(s) failed - see the JSON report above.", failed)
    return 0


if __name__ == "__main__":
    sys.exit(main())
