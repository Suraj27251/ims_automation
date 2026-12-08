# Automated Daily WhatsApp Reminders

Sends renewal reminders every day without anyone opening the dashboard.
Runs from **cPanel cron** calling a Python CLI — no background threads, no
in-process scheduler (the app runs under Passenger, where worker processes
start and stop at will).

## What gets sent

Targets are chosen by `expiry_date` in SQL, **not** by the stored `category`
column, so a stale sync can never push the wrong template.

| Bucket | SQL on `renewal_records.expiry_date` | Template | Params | Frequency |
|---|---|---|---|---|
| Today | `= today` | `recharge_today1` | name, plan | **2× / day** (09:00, 18:00 IST) |
| Expired | `< today` and `>= today - EXPIRED_LOOKBACK_DAYS` | `pack_expiry_alert` | name, plan, expiry | **1× / day** (10:00 IST) |
| Upcoming | `> today` and `<= today + UPCOMING_WINDOW_DAYS` | `expiry_to_date` | plan, expiry | **1× / day** (10:00 IST) |

Default scope is 3 days either side of expiry. A customer is therefore
messaged about 2 times on their expiry day, and once a day for the 3 days
before and 3 days after it.

## Jobs

| Job | Buckets | Default time (IST) |
|---|---|---|
| `today-am` | today | 09:00 |
| `today-pm` | today | 18:00 |
| `daily` | expired + upcoming | 10:00 |

## Crontab (cPanel → Cron Jobs)

The host these jobs run on uses `America/New_York` (UTC-5, with daylight
saving), while IST is a fixed UTC+5:30 — **10h30m ahead**. Each job is
therefore triggered twice and `cron_automation.sh` sets
`AUTOMATION_WINDOW_GUARD=1`, so only the run that lands inside the job's IST
window actually sends (`in_job_window` in `automation.py`).

```cron
# today-am -> 09:00 IST
30 22 * * * /bin/bash /home/countrylinks/public_html/ims_automation/cron_automation.sh today-am
30 23 * * * /bin/bash /home/countrylinks/public_html/ims_automation/cron_automation.sh today-am
# today-pm -> 18:00 IST
30 7  * * * /bin/bash /home/countrylinks/public_html/ims_automation/cron_automation.sh today-pm
30 8  * * * /bin/bash /home/countrylinks/public_html/ims_automation/cron_automation.sh today-pm
# daily -> 10:00 IST
30 23 * * * /bin/bash /home/countrylinks/public_html/ims_automation/cron_automation.sh daily
30 0  * * * /bin/bash /home/countrylinks/public_html/ims_automation/cron_automation.sh daily
```

The first hour of each pair is the winter (EST) trigger, the second the
daylight (EDT) one; the guard makes the other one a no-op, and
`automation_runs` would block a second send for the same day anyway.

Cron runs on server time. The script also sets `TZ` to `AUTOMATION_TIMEZONE`
before importing the app, so "today" is always the IST date regardless of the
host clock. On a server that is already IST, use a single trigger each at
`0 9`, `0 18` and `0 10` and leave the guard on.

## Configuration (`.env`)

```ini
AUTOMATION_ENABLED=false          # master switch; cron is a no-op until true
AUTOMATION_TIMEZONE=Asia/Kolkata
AUTOMATION_TODAY_TEMPLATE=recharge_today1
AUTOMATION_EXPIRED_TEMPLATE=pack_expiry_alert
AUTOMATION_UPCOMING_TEMPLATE=expiry_to_date
EXPIRED_LOOKBACK_DAYS=3
UPCOMING_WINDOW_DAYS=3
AUTO_DEDUPE_HOURS=6               # must stay below the gap between am and pm
AUTOMATION_DAILY_CAP=1000         # total automated sends per day
AUTOMATION_BATCH_LIMIT=500        # rows per bucket per run
AUTOMATION_SEND_DELAY_SECONDS=0.3 # pause between API calls
```

## Manual runs

```bash
python send_automated.py --job today-am --dry-run     # no claims, no sends
python send_automated.py --job daily --dry-run        # preview expired + upcoming
python send_automated.py --job today-pm --limit 3     # real send, 3 records only
```

`--dry-run` prints a JSON report of what *would* be sent and touches nothing.
Real runs print the same report with `sent` / `failed` / `skipped` counts.

Exit codes: `0` ran, `1` aborted, `2` automation disabled, `3` another run holds the lock.

## Why nobody gets messaged twice

1. **`automation_runs`** — `UNIQUE (run_date, job_name)`. A job completes at
   most once per day; a run that *failed* may be retried.
2. **`automation_dispatch`** — `UNIQUE (run_date, slot, template_name, mobile)`.
   Each send is claimed with `INSERT IGNORE` *before* the API call, so a
   restart, an overlapping cron or a double-loaded worker cannot resend.
   Because `mobile` is in the key, two records with the same number get one
   message.
3. **`AUTO_DEDUPE_HOURS`** — a customer who received the same template within
   the last N hours is skipped. This also covers messages an operator sent
   manually from the dashboard: the check compares the **last 10 digits**, so a
   manual send logged as `9876543210` matches the cron's `919876543210` (and
   formatted `+91 …` rows) instead of being repeated by the next slot.
   The lookup runs **once per bucket**, not per customer: it loads the recent
   recipients with an index-friendly query (`template_name`, `status`,
   `sent_at` are all indexed) and the phone matching happens in memory, so no
   `RIGHT()`/`REPLACE()` scan of `whatsapp_campaign_logs` is needed.
4. **`logs/automation.lock`** — non-blocking `flock`, so two runs never overlap.
5. Sends go through `WhatsAppService.send_template(..., skip_duplicate_check=True)`
   so the old 24-hour guard doesn't block the evening run; the slot + dedupe
   logic above replaces it.

All sends are still written to `whatsapp_campaign_logs` with
`operator_name = 'automation'`, so the existing logs page, delivery status
webhook and dashboard counters keep working unchanged.

## New tables

Created automatically by `init_automation_tables()` on first run (also part of
`init_tables()`):

- `automation_runs` — one row per job per day (status, counts, timings).
- `automation_dispatch` — one row per claimed message (idempotency + audit).

To see today's activity:

```sql
SELECT run_date, job_name, status, targets, sent, failed, skipped
FROM automation_runs WHERE run_date = CURDATE();

SELECT slot, template_name, status, COUNT(*) AS n
FROM automation_dispatch WHERE run_date = CURDATE()
GROUP BY slot, template_name, status;
```

## Logs

Everything this feature does goes to one dedicated rotating file:

```
logs/automation.log        active file (2 MB, 5 backups by default)
logs/automation-cron.log   raw stdout/stderr copy from cron_automation.sh
```

Only the feature's own loggers are written there (`send_automated`,
`renewal_system.services.automation`, `renewal_system.services.inbox`,
`renewal_system.models.database`) — the rest of the app stays out of it.

Each run logs a start line with the full effective configuration, one line per
bucket with its date window and target count, one line per decision, and an
end line with totals:

```
2026-03-04 09:00:01 | INFO | renewal_system.services.automation | RUN START job=today-am dry_run=False date=2026-03-04 tz=Asia/Kolkata enabled=True templates=today=recharge_today1 lookback=3d window=3d dedupe=6h cap=1000 batch=500 remaining_today=1000 inbox_sync=True
2026-03-04 09:00:02 | INFO | renewal_system.services.automation | Bucket today: template=recharge_today1 window=2026-03-04..2026-03-04 targets=128
2026-03-04 09:00:03 | INFO | renewal_system.services.automation | SENT renewal_id=91 phone=9876543210 template=recharge_today1 wamid=wamid.HBgL... slot=am
2026-03-04 09:00:03 | INFO | renewal_system.services.automation | Inbox mirror: renewal_id=91 conversation_id=42 whatsapp_message_id=wamid.HBgL... status=sent
2026-03-04 09:00:03 | INFO | renewal_system.services.inbox | Inbox reminder written: phone=9876543210 conversation_id=42 message_id=517 whatsapp_message_id=wamid.HBgL... status=sent sender_type=ai
2026-03-04 09:00:40 | INFO | renewal_system.services.automation | Bucket today summary: targets=128 sent=126 failed=0 skipped=2 would_send=0 reasons={'recently_sent': 2}
2026-03-04 09:00:40 | INFO | renewal_system.services.automation | RUN END job=today-am status=ok date=2026-03-04 targets=128 sent=126 failed=0 skipped=2 would_send=0 inbox_written=126 capped=False errors=0 elapsed=39.0s
```

Skip reasons counted per bucket: `recently_sent`, `invalid_phone`,
`already_dispatched`, `daily_cap`. Failures log the WhatsApp error and appear in
`RUN END`/`errors`; an aborted run logs the traceback and marks the run `failed`
so it can be retried the same day.

Tune the file with `AUTOMATION_LOG_FILE` (absolute path recommended),
`AUTOMATION_LOG_MAX_BYTES` and `AUTOMATION_LOG_BACKUPS`. Watch it live:

```bash
tail -f logs/automation.log
grep -E "SENT|failed|aborted|RUN END" logs/automation.log | tail -50
grep "RUN END" logs/automation.log            # one summary per job per day
```

## Rollout checklist

1. Pull the code, `pip install -r requirements.txt` (no new dependencies).
2. Add the automation block to `.env`, keeping `AUTOMATION_ENABLED=false`.
3. `python send_automated.py --job daily --dry-run` — check counts/templates.
4. `python send_automated.py --job today-am --dry-run` — check today's bucket.
5. `python send_automated.py --job daily --limit 3` — real send to 3 people.
6. Confirm delivery on the dashboard logs, then set `AUTOMATION_ENABLED=true`.
7. Add the three crontab lines; watch `logs/automation.log`.

## WhatsApp inbox visibility

Every automated reminder is also written into the shared inbox tables in the
same database, so it appears in the CountryLink inbox sidebar and chat thread
without anyone opening a dashboard:

- `whatsapp_conversations` — the sidebar row. Reused by phone (10-digit, with a
  fallback for legacy `91XXXXXXXXXX` rows) or created once; then
  `last_message`, `last_message_at` and `updated_at` are refreshed.
- `whatsapp_messages` — the chat bubble: `sender_type='ai'`, `message_type='text'`,
  `status='sent'`, `whatsapp_message_id` = the Meta wamid from the just-completed
  template send (or `reminder-<conversation_id>-<YYYYMMDDHHMM>` for a DB-only row).

Both writes happen in one transaction (`renewal_system/services/inbox.py`).
The reminder never touches `unread_count`, `last_customer_message_at` or
`needs_human` — an outbound message must not create an unread badge, open the
24-hour free-form window, or flag a human takeover. Numbers with
`opted_out = 1` are skipped.

Idempotency is the UNIQUE `whatsapp_messages.whatsapp_message_id`: a replayed
reminder is rejected instead of creating a second bubble.

`INBOX_SYNC_ENABLED=false` turns the mirror off. An inbox failure is logged and
never undoes a successful WhatsApp send.

Check today's mirrors:

```sql
SELECT id, conversation_id, sender_type, whatsapp_message_id, status, created_at
FROM whatsapp_messages WHERE sender_type = 'ai' ORDER BY id DESC LIMIT 5;

SELECT id, phone, last_message, last_message_at, unread_count,
       last_customer_message_at, needs_human, updated_at
FROM whatsapp_conversations ORDER BY updated_at DESC LIMIT 5;
```

## Notes / limits

- The 06:00 job (`cron_run.sh`) still refreshes `renewal_records`. Leave it in
  place — the reminder jobs read from that table.
- Customers are only messaged if they exist in `renewal_records` (the same
  population the dashboard shows). The 06:00 sync already skips customers who
  renewed, so automation inherits that filtering.
- `AUTOMATION_DAILY_CAP` counts automated sends only, per day across all jobs.
  When it is hit, remaining records are reported as `skipped` and `capped: true`.
- Failed sends are marked `failed` in `automation_dispatch` and are **not**
  retried in the same slot (this avoids hammering the API with a bad token).
  They are visible in the run report and in your server email/log.
