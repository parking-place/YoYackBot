"""Transaction-local scheduling and progress for first imports and missing arrivals."""

import secrets
import sqlite3
from datetime import UTC, datetime, timedelta

import discord

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
RESUME_LOOKBACK_US = 60 * 1_000_000


def _us(value: datetime) -> int:
    if value.tzinfo is None:
        raise ValueError("Recheck timestamps must be timezone aware")
    delta = value.astimezone(UTC) - EPOCH
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def start_progress(
    connection: sqlite3.Connection, guild_id: int, channel_id: int, *,
    token: str, started_us: int, kind: str, cursor: int,
) -> None:
    """Begin counting a new collection run (F02) inside the caller's transaction."""
    connection.execute(
        "INSERT OR REPLACE INTO backfill_progress (guild_id, channel_id, token, run_started_us, "
        "kind, pages, last_cursor, last_progress_us) VALUES (?, ?, ?, ?, ?, 0, ?, NULL)",
        (guild_id, channel_id, token, started_us, kind, cursor),
    )


def advance_progress(
    connection: sqlite3.Connection, guild_id: int, channel_id: int, *,
    token: str, started_us: int, cursor: int, next_cursor: int, at_us: int,
) -> None:
    """Count one committed page only when it continues the run this version started.

    A page committed by a writer that does not count (an older release, or a run begun before
    the upgrade) breaks the cursor chain, so the run's page count becomes unknown, never a guess.
    """
    row = connection.execute(
        "SELECT token, run_started_us, kind, pages, last_cursor FROM backfill_progress "
        "WHERE guild_id=? AND channel_id=?", (guild_id, channel_id),
    ).fetchone()
    same_run = row is not None and row[0] == token and row[1] == started_us
    pages = row[3] + 1 if same_run and row[3] is not None and row[4] == cursor else None
    connection.execute(
        "INSERT OR REPLACE INTO backfill_progress (guild_id, channel_id, token, run_started_us, "
        "kind, pages, last_cursor, last_progress_us) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (guild_id, channel_id, token, started_us, row[2] if same_run else "unknown", pages,
         next_cursor, at_us),
    )


def reset_recheck(
    connection: sqlite3.Connection, guild_id: int, channel_id: int, *,
    now: datetime, retention_days: int, reason: str,
) -> bool:
    """Replace one channel's work with a full retained pass inside the caller's transaction.

    ``started_us`` is also a strictly advancing generation. During history, ``finished_us``
    stores the actual frozen upper boundary so same-tick generations never extend the range.
    Existing watch tokens, notification IDs and permission blocks are preserved.
    """
    if not 1 <= retention_days <= 30:
        raise ValueError("Retention must be between 1 and 30 days")
    end_us = _us(now)
    cutoff_us = _us(now - timedelta(days=retention_days))
    before_id = discord.utils.time_snowflake(now, high=True) + 1
    row = connection.execute(
        "SELECT b.started_us, b.token FROM backfill_state b JOIN watched_channels w "
        "ON b.guild_id=w.guild_id AND b.channel_id=w.channel_id "
        "WHERE b.guild_id=? AND b.channel_id=?", (guild_id, channel_id),
    ).fetchone()
    if row is None:
        watched = connection.execute(
            "SELECT 1 FROM watched_channels WHERE guild_id=? AND channel_id=?",
            (guild_id, channel_id),
        ).fetchone()
        if watched is None:
            return False
        token = secrets.token_hex(16)
        connection.execute(
            "INSERT INTO backfill_state (guild_id, channel_id, token, first_watch, started_us, "
            "cutoff_us, before_id) VALUES (?, ?, ?, 0, ?, ?, ?)",
            (guild_id, channel_id, token, end_us - 1, cutoff_us, before_id),
        )
        row = (end_us - 1, token)
    generation = max(end_us, row[0] + 1)
    connection.execute(
        "DELETE FROM coverage_recheck WHERE guild_id=? AND channel_id=?",
        (guild_id, channel_id),
    )
    connection.execute(
        "INSERT INTO coverage_recheck (guild_id, channel_id, start_us, end_us, reason) "
        "VALUES (?, ?, ?, ?, ?)", (guild_id, channel_id, cutoff_us, end_us, reason),
    )
    connection.execute(
        "UPDATE backfill_state SET phase='history', started_us=?, cutoff_us=?, before_id=?, "
        "finished_us=?, overlap_start_us=NULL, overlap_before_id=NULL, verified_us=NULL, "
        "retry_at_us=0 WHERE guild_id=? AND channel_id=?",
        (generation, cutoff_us, before_id, end_us, guild_id, channel_id),
    )
    start_progress(
        connection, guild_id, channel_id, token=row[1], started_us=generation, kind="recheck",
        cursor=before_id,
    )
    return True


def resume_recheck(
    connection: sqlite3.Connection, guild_id: int, channel_id: int, *,
    start: datetime | None, end: datetime, retention_days: int,
) -> None:
    """Catch up arrivals without advancing past any unfinished History pages."""
    key = (guild_id, channel_id)
    row = connection.execute(
        "SELECT token, started_us, phase, overlap_start_us, verified_us, "
        "finished_us, overlap_before_id "
        "FROM backfill_state WHERE guild_id=? AND channel_id=?", key,
    ).fetchone()
    if row is None:
        reset_recheck(connection, *key, now=end, retention_days=retention_days, reason="missing")
        return
    token, started, phase, overlap, verified, finished, cursor = row
    end_us = _us(end)
    generation = max(end_us, started + 1)
    if phase == "overlap" and overlap is not None and finished is not None and cursor:
        # The cursor descends. Preserve its unvisited prefix as the remaining History
        # work, then collect a new tail starting exactly at the old frozen upper bound.
        upper = discord.utils.time_snowflake(EPOCH + timedelta(microseconds=finished), high=True) + 1
        if cursor < upper:
            connection.execute(
                "UPDATE backfill_state SET phase='history', cutoff_us=?, before_id=?, "
                "overlap_start_us=NULL, overlap_before_id=NULL WHERE guild_id=? AND channel_id=?",
                (overlap, cursor, *key),
            )
            phase = "history"
    if phase == "history":
        # The existing cursor still covers the past. Its eventual overlap covers this gap.
        # Freeze the original upper bound and fence out pages fetched before this resume.
        connection.execute(
            "UPDATE backfill_state SET finished_us=COALESCE(finished_us, started_us), "
            "started_us=? WHERE guild_id=? AND channel_id=?", (generation, *key),
        )
        connection.execute(
            "UPDATE backfill_progress SET run_started_us=? WHERE guild_id=? AND channel_id=? "
            "AND token=? AND run_started_us=?", (generation, *key, token, started),
        )
        return

    floor = _us(end - timedelta(days=retention_days))
    # A live disconnect provides its own boundary. At boot use the last healthy
    # checkpoint, never a message timestamp that might come from a later partial read.
    if phase == "overlap":
        # An untouched overlap already includes its safety margin. A restart must
        # retain its original start even though verified_us was cleared on admission.
        lower = overlap if overlap is not None else floor
    else:
        boundary = _us(start) if start is not None else verified
        lower = boundary - RESUME_LOOKBACK_US if boundary is not None else floor
    lower = max(floor, min(end_us - RESUME_LOOKBACK_US, lower))
    cursor = discord.utils.time_snowflake(end, high=True) + 1
    connection.execute(
        "UPDATE backfill_state SET phase='overlap', started_us=?, finished_us=?, "
        "overlap_start_us=?, overlap_before_id=?, verified_us=NULL "
        "WHERE guild_id=? AND channel_id=?", (generation, end_us, lower, cursor, *key),
    )
    connection.execute("DELETE FROM coverage_recheck WHERE guild_id=? AND channel_id=?", key)
    connection.execute(
        "INSERT INTO coverage_recheck (guild_id, channel_id, start_us, end_us, reason) "
        "VALUES (?, ?, ?, ?, 'gateway_resume')", (*key, lower, end_us),
    )
    start_progress(
        connection, *key, token=token, started_us=generation, kind="resume", cursor=cursor,
    )
