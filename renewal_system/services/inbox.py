"""Write automated reminder messages into the shared WhatsApp inbox tables.

The CountryLink management system's inbox (``GET /whatsapp``) reads **only**
two MySQL tables in the shared database:

* ``whatsapp_conversations`` — one row per customer, i.e. the sidebar entry
* ``whatsapp_messages``      — one row per chat bubble, i.e. the thread

Inserting a message row alone never shows up: the sidebar is built from
``whatsapp_conversations`` and the thread joins on ``conversation_id``. Both
writes therefore happen in one transaction here, and the conversation's
``last_message`` / ``last_message_at`` / ``updated_at`` are refreshed so the
sidebar preview and ordering move to the top.

Deliberately untouched for an outbound reminder:

* ``unread_count``            — a message the customer receives must not bump
                                the operator's unread badge.
* ``last_customer_message_at``— drives the 24h free-form window and the
                                active/expiring/inactive badge.
* ``needs_human``             — a reminder is not a human takeover.

A row in this database only makes the message *visible* in the inbox. Actual
delivery needs the Meta Cloud API call, which the caller performs first; the
returned wamid is then stored as ``whatsapp_message_id`` so later delivery
webhooks can find the bubble.
"""

import logging
from datetime import datetime

try:  # Python 3.9+
    from zoneinfo import ZoneInfo

    _INBOX_TZ = ZoneInfo("Asia/Kolkata")
except Exception:  # pragma: no cover - tzdata unavailable
    _INBOX_TZ = None

logger = logging.getLogger(__name__)

SENDER_AI = "ai"          # automated / system message, rendered with an AI badge
SENDER_HUMAN = "human"    # operator-sent message
MESSAGE_TYPE_TEXT = "text"
STATUS_SENT = "sent"


def _inbox_now() -> datetime:
    """Naive IST wall-clock timestamp, the clock the inbox app stores.

    The inbox app writes ``whatsapp_conversations`` times in IST while
    ``whatsapp_messages`` follows the MySQL session clock (``SYSTEM``, i.e. EST
    on this cPanel host). Stamping the sidebar preview with ``NOW()`` therefore
    recorded the reminder hours in the past and pushed it down the sidebar, so
    the preview is written on the inbox app's clock instead.
    """
    if _INBOX_TZ is not None:
        return datetime.now(_INBOX_TZ).replace(tzinfo=None)
    return datetime.now()


def normalize_inbox_phone(mobile) -> str:
    """Return the inbox's 10-digit Indian number, or "" if unusable.

    The inbox stores and looks numbers up as 10 digits, so strip ``+``,
    spaces, dashes and a leading ``91`` / ``091`` country prefix.
    """
    if mobile is None:
        return ""

    digits = "".join(ch for ch in str(mobile) if ch.isdigit())
    if not digits:
        return ""

    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    elif len(digits) == 11 and digits.startswith("91"):
        digits = digits[2:]

    return digits if len(digits) == 10 else ""


def reminder_message_id(conversation_id: int, moment: datetime = None) -> str:
    """Deterministic fallback id used when Meta returns no wamid.

    Scoped to the minute, so replaying the same reminder in the same minute is
    rejected by the UNIQUE index instead of creating a second bubble.
    """
    moment = moment or datetime.now()
    return f"reminder-{conversation_id}-{moment.strftime('%Y%m%d%H%M')}"


def _is_duplicate_key_error(exc) -> bool:
    return getattr(exc, "errno", None) == 1062 or "1062" in str(exc)


def _find_conversation(cursor, phone: str):
    """Return (id, opted_out) for a 10-digit phone, or (None, 0)."""
    cursor.execute(
        "SELECT id, opted_out FROM whatsapp_conversations WHERE phone = %s LIMIT 1",
        (phone,),
    )
    row = cursor.fetchone()
    if row:
        return row["id"], int(row.get("opted_out") or 0)

    # Legacy rows may be stored as 91XXXXXXXXXX.
    cursor.execute(
        "SELECT id, opted_out FROM whatsapp_conversations "
        "WHERE RIGHT(phone, 10) = %s ORDER BY updated_at DESC LIMIT 1",
        (phone,),
    )
    row = cursor.fetchone()
    if row:
        return row["id"], int(row.get("opted_out") or 0)

    return None, 0


def _conversation_exists(cursor, conversation_id: int) -> bool:
    cursor.execute(
        "SELECT id FROM whatsapp_conversations WHERE id = %s", (conversation_id,)
    )
    return cursor.fetchone() is not None


def record_outbound_reminder(config, phone, customer_name, message_text,
                             whatsapp_message_id: str = None,
                             sender_type: str = SENDER_AI,
                             message_type: str = MESSAGE_TYPE_TEXT) -> dict:
    """Insert a reminder into the inbox conversation and its thread.

    Call this **after** a successful Meta send, passing the returned wamid.

    Args:
        config: Application config (MySQL credentials).
        phone: Recipient mobile, any common format.
        customer_name: Display name for a newly created conversation.
        message_text: Text shown in the chat bubble and sidebar preview.
        whatsapp_message_id: Meta wamid, or None for a DB-only reminder.
        sender_type: ``ai`` (automated) or ``human`` (operator).
        message_type: ``text`` unless media_url is set.

    Returns:
        Dict with ``status`` (sent | duplicate | skipped_opted_out |
        skipped_invalid_phone) plus ids when written.
    """
    from renewal_system.models.database import get_db_cursor

    normalized = normalize_inbox_phone(phone)
    if not normalized:
        logger.warning("Inbox reminder skipped: unusable phone %r", phone)
        return {"status": "skipped_invalid_phone", "phone": phone}

    text = (message_text or "").strip()
    if not text:
        return {"status": "skipped_empty_text", "phone": normalized}

    name = (customer_name or "").strip() or normalized
    stamp = _inbox_now()

    with get_db_cursor(config) as cursor:
        conversation_id, opted_out = _find_conversation(cursor, normalized)

        if conversation_id and opted_out:
            logger.info("Inbox reminder skipped: %s opted out", normalized)
            return {"status": "skipped_opted_out", "phone": normalized,
                    "conversation_id": conversation_id}

        if not conversation_id:
            cursor.execute(
                """
                INSERT INTO whatsapp_conversations
                    (phone, customer_name, last_message, last_message_at,
                     unread_count, ai_replied, ai_enabled, human_takeover,
                     created_at, updated_at)
                VALUES (%s, %s, %s, %s, 0, 0, 1, 0, %s, %s)
                """,
                (normalized, name, text, stamp, stamp, stamp),
            )
            conversation_id = cursor.lastrowid

        wamid = whatsapp_message_id or reminder_message_id(conversation_id)

        # Idempotency: the UNIQUE whatsapp_message_id rejects a replayed
        # reminder, so a retried job cannot create a second bubble.
        cursor.execute(
            "SELECT id FROM whatsapp_messages WHERE whatsapp_message_id = %s LIMIT 1",
            (wamid,),
        )
        existing = cursor.fetchone()
        if existing:
            logger.info(
                "Inbox reminder already recorded: conversation_id=%s whatsapp_message_id=%s message_id=%s",
                conversation_id, wamid, existing["id"],
            )
            return {
                "status": "duplicate",
                "conversation_id": conversation_id,
                "message_id": existing["id"],
                "whatsapp_message_id": wamid,
            }

        # A conversation can be deleted between the lookup and the insert on a
        # busy inbox; re-create it rather than writing an orphan bubble.
        if not _conversation_exists(cursor, conversation_id):
            cursor.execute(
                """
                INSERT INTO whatsapp_conversations
                    (phone, customer_name, last_message, last_message_at,
                     unread_count, ai_replied, ai_enabled, human_takeover,
                     created_at, updated_at)
                VALUES (%s, %s, %s, %s, 0, 0, 1, 0, %s, %s)
                """,
                (normalized, name, text, stamp, stamp, stamp),
            )
            conversation_id = cursor.lastrowid
            wamid = whatsapp_message_id or reminder_message_id(conversation_id)

        try:
            cursor.execute(
                """
                INSERT INTO whatsapp_messages
                    (conversation_id, whatsapp_message_id, sender_type, phone,
                     message_text, message_type, media_url, status, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, NULL, %s, NOW())
                """,
                (conversation_id, wamid, sender_type, normalized,
                 text, message_type, STATUS_SENT),
            )
        except Exception as exc:  # noqa: BLE001 - 1062 means already written
            if _is_duplicate_key_error(exc):
                logger.info("Inbox reminder deduplicated on insert: %s", wamid)
                return {"status": "duplicate", "conversation_id": conversation_id,
                        "whatsapp_message_id": wamid}
            raise
        message_id = cursor.lastrowid

        # Rule B: the sidebar is rebuilt from this row, so refresh the preview.
        cursor.execute(
            """
            UPDATE whatsapp_conversations
            SET last_message = %s,
                last_message_at = %s,
                updated_at = %s
            WHERE id = %s
            """,
            (text, stamp, stamp, conversation_id),
        )

    logger.info(
        "Inbox reminder written: phone=%s conversation_id=%s message_id=%s "
        "whatsapp_message_id=%s status=%s sender_type=%s",
        normalized, conversation_id, message_id, wamid, STATUS_SENT, sender_type,
    )
    return {
        "status": STATUS_SENT,
        "phone": normalized,
        "conversation_id": conversation_id,
        "message_id": message_id,
        "whatsapp_message_id": wamid,
    }
