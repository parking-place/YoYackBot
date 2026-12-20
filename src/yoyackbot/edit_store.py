"""Durable, bounded verification of messages with ambiguous Gateway edit times."""

import sqlite3
from dataclasses import dataclass
from datetime import datetime

from yoyackbot.backfill_state import reset_recheck
from yoyackbot.domain import MessageRecord
from yoyackbot.message_store import SQLiteMessageStore, _microseconds, _store_error

MAX_PENDING = 64
_DELAY_US = 2_000_000
_RETRY_US = (2_000_000, 4_000_000)
_KEY = "guild_id=? AND channel_id=? AND message_id=?"
_JOIN = (
    "FROM pending_edits p JOIN messages m USING (guild_id, channel_id, message_id) "
    "JOIN watched_channels w USING (guild_id, channel_id) "
    "LEFT JOIN backfill_state b USING (guild_id, channel_id) "
)


@dataclass(frozen=True)
class EditCheck:
    guild_id: int
    channel_id: int
    message_id: int
    token: str | None
    started_us: int | None
    cached_at_us: int
    due_us: int
    attempts: int


def _fallback(
    store: SQLiteMessageStore, db: sqlite3.Connection, guild_id: int, channel_id: int,
    now: datetime,
) -> None:
    """Collapse the queue without ever rewinding an active History or overlap cursor."""
    key = (guild_id, channel_id)
    db.execute("DELETE FROM pending_edits WHERE guild_id=? AND channel_id=?", key)
    state = db.execute(
        "SELECT phase FROM backfill_state WHERE guild_id=? AND channel_id=?", key,
    ).fetchone()
    if state is None or state[0] == "ready":
        reset_recheck(
            db, *key, now=now, retention_days=store.retention_days, reason="edit_fallback",
        )
    else:
        db.execute(
            "INSERT INTO pending_edits (guild_id, channel_id, message_id, due_us, observed_us) "
            "VALUES (?, ?, 0, 0, ?)", (*key, _microseconds(now)),
        )


def queue_edit(
    store: SQLiteMessageStore, db: sqlite3.Connection, guild_id: int, channel_id: int,
    message_id: int, now: datetime, observed_us: int,
) -> str:
    """Called inside the Gateway write. A duplicate cannot push out the first deadline."""
    key = (guild_id, channel_id)
    if db.execute(
        "UPDATE pending_edits SET observed_us=? WHERE " + _KEY,
        (observed_us, *key, message_id),
    ).rowcount:
        return "coalesced"
    count, first = db.execute(
        "SELECT COUNT(*), MIN(message_id) FROM pending_edits WHERE guild_id=? AND channel_id=?",
        key,
    ).fetchone()
    if first == 0:
        return "coalesced"
    if count >= MAX_PENDING:
        _fallback(store, db, *key, now)
        return "overflow"
    db.execute(
        "INSERT INTO pending_edits (guild_id, channel_id, message_id, due_us, observed_us) "
        "VALUES (?, ?, ?, ?, ?)", (*key, message_id, _microseconds(now) + _DELAY_US, observed_us),
    )
    return "queued"


def next_edit(store: SQLiteMessageStore) -> EditCheck | None:
    """Reserve one due lookup. A cancelled lookup becomes due again after two seconds."""
    try:
        with store._connection() as db, db:
            if db.execute(
                "SELECT 1 FROM pending_edits WHERE due_us<=? LIMIT 1",
                (_microseconds(store.clock()),),
            ).fetchone() is None:
                return None
            db.execute("BEGIN IMMEDIATE")
            now = store.clock()
            marker = db.execute(
                "SELECT p.guild_id, p.channel_id FROM pending_edits p "
                "JOIN backfill_state b USING (guild_id, channel_id) "
                "JOIN watched_channels w USING (guild_id, channel_id) "
                "WHERE p.message_id=0 AND b.phase='ready' ORDER BY p.observed_us LIMIT 1"
            ).fetchone()
            if marker is not None:
                _fallback(store, db, *marker, now)
            row = db.execute(
                "SELECT p.guild_id, p.channel_id, p.message_id, b.token, b.started_us, "
                "m.cached_at_us, p.attempts " + _JOIN +
                "WHERE p.message_id>0 AND p.due_us<=? AND m.created_at_us>=? "
                "ORDER BY p.due_us, p.observed_us LIMIT 1",
                (_microseconds(now), store._cutoff_us()),
            ).fetchone()
            if row is None:
                return None
            # Move a frequently changing row behind other due work, even if every
            # response is stale. The new deadline also fences out an earlier claim.
            due_us = _microseconds(now) + _DELAY_US
            db.execute("UPDATE pending_edits SET due_us=? WHERE " + _KEY, (due_us, *row[:3]))
            return EditCheck(*row[:6], due_us, row[6])
    except sqlite3.Error as exc:
        raise _store_error("Edit reservation failed", exc) from exc


def _finish(
    store: SQLiteMessageStore, check: EditCheck, record: MessageRecord | None, *,
    failed: bool, permission: bool = False,
) -> str:
    key = (check.guild_id, check.channel_id, check.message_id)
    try:
        with store._connection() as db, db:
            db.execute("BEGIN IMMEDIATE")
            now = store.clock()
            cutoff = store._cutoff_us()
            row = db.execute(
                "SELECT m.author_id, m.created_at_us, m.edited_at_us, m.content " + _JOIN +
                "WHERE p.guild_id=? AND p.channel_id=? AND p.message_id=? "
                "AND b.token IS ? AND b.started_us IS ? AND m.cached_at_us=? "
                "AND p.due_us=? AND p.attempts=?",
                (*key, check.token, check.started_us, check.cached_at_us, check.due_us,
                 check.attempts),
            ).fetchone()
            if row is None:
                return "stale"
            author, created, edited, content = row
            if created < cutoff:
                db.execute("DELETE FROM pending_edits WHERE " + _KEY, key)
                return "stale"
            if not failed and record is None:
                db.execute(
                    "INSERT OR REPLACE INTO deleted_messages "
                    "(guild_id, channel_id, message_id, deleted_at_us) VALUES (?, ?, ?, ?)",
                    (*key, _microseconds(now)),
                )
                db.execute("DELETE FROM messages WHERE " + _KEY, key)
                return "deleted"
            if record is not None and (
                (record.guild_id, record.channel_id, record.message_id) == key
                and record.author_id == author and _microseconds(record.created_at) == created
                and record.created_at <= now
                and (record.edited_at is None or record.created_at <= record.edited_at <= now)
            ):
                revision = _microseconds(record.edited_at) if record.edited_at is not None else None
                unchanged = revision == edited and record.content == content
                newer = revision is not None and (edited is None or revision > edited)
                if (unchanged or newer) and store._upsert(db, record, now, cutoff_us=cutoff):
                    db.execute("DELETE FROM pending_edits WHERE " + _KEY, key)
                    return "unchanged" if unchanged else "updated"
            if not permission and check.attempts >= len(_RETRY_US):
                _fallback(store, db, *key[:2], now)
                return "fallback"
            delay = 60_000_000 if permission else _RETRY_US[check.attempts]
            db.execute(
                "UPDATE pending_edits SET due_us=?, attempts=attempts+? WHERE " + _KEY,
                (_microseconds(now) + delay, int(not permission), *key),
            )
            return "permission" if permission else "retry"
    except sqlite3.Error as exc:
        raise _store_error("Edit verification failed", exc) from exc


def resolve_edit(
    store: SQLiteMessageStore, check: EditCheck, record: MessageRecord | None,
) -> str:
    """Only a confirmed Discord Unknown Message (10008) may be passed as None."""
    return _finish(store, check, record, failed=False)


def retry_edit(store: SQLiteMessageStore, check: EditCheck, *, permission: bool = False) -> str:
    return _finish(store, check, None, failed=True, permission=permission)
