"""Restart-safe append-only recovery and healthy Gateway checkpoints."""

import asyncio
import sqlite3
from dataclasses import replace
from datetime import timedelta

import discord
import pytest
from test_p2_backfill import NOW, Pages, finish, message, record, setup

from yoyackbot.backfill import BackfillError, InitialBackfill, SQLiteBackfillStore


def test_boot_recovers_from_checkpoint_even_with_newer_cached_messages(tmp_path):
    now, path, store, messages, channel = setup(tmp_path)
    asyncio.run(finish(InitialBackfill(store, Pages()), store, channel))
    ready = store.get(1, 99)
    healthy = NOW + timedelta(days=2)
    assert store.checkpoint(healthy) == 1
    assert store.checkpoint(NOW) == 0
    assert store.get(1, 99) == replace(ready, verified_us=int(healthy.timestamp()) * 1_000_000)

    now[0] = healthy + timedelta(hours=1)
    older = message(healthy - timedelta(seconds=61), 1)
    missed = message(healthy + timedelta(seconds=25), 2)
    observed = message(now[0] - timedelta(seconds=1), 3)
    messages.upsert(record(observed), cached_at=now[0])
    reopened = SQLiteBackfillStore(path, clock=lambda: now[0])
    assert reopened.schedule_resume(start=None, end=now[0]) == 1
    assert reopened.checkpoint(now[0] + timedelta(seconds=1)) == 0
    source = Pages([older, missed, observed])
    asyncio.run(finish(InitialBackfill(reopened, source), reopened, channel))
    lower = discord.utils.time_snowflake(healthy - timedelta(seconds=60)) - 1
    assert len(source.calls) == 1 and source.calls[0][1] == lower
    rows = messages.recent(1, 99, healthy - timedelta(hours=1), now[0])
    assert [row.message_id for row in rows] == [missed.id, observed.id]


@pytest.mark.parametrize("pending", [
    "UPDATE backfill_state SET blocked_reason='permission'",
    "UPDATE backfill_state SET first_watch=1, ready_notice_id=NULL",
    "INSERT INTO coverage_recheck VALUES (1, 99, 1, 2, 'legacy')",
    "INSERT INTO pending_edits VALUES (1, 99, 100, 1, 0, 1)",
])
def test_checkpoint_never_advances_blocked_or_pending_channels(tmp_path, pending):
    _, path, store, _, channel = setup(tmp_path)
    asyncio.run(finish(InitialBackfill(store, Pages()), store, channel))
    with sqlite3.connect(path) as connection:
        connection.execute(pending)
    state = store.get(1, 99)
    assert store.checkpoint(NOW + timedelta(hours=1)) == 0
    assert store.get(1, 99) == state


def test_restart_mid_gap_resumes_exact_cursor_then_fetches_new_tail(tmp_path):
    now, path, store, messages, channel = setup(tmp_path)
    asyncio.run(finish(InitialBackfill(store, Pages()), store, channel))
    source = Pages(message(NOW + timedelta(seconds=1), i) for i in range(205))
    now[0] += timedelta(seconds=2)
    store.schedule_resume(start=NOW, end=now[0])
    assert asyncio.run(InitialBackfill(store, source).step(channel, store.get(1, 99)))
    partial = store.get(1, 99)
    assert partial.phase == "overlap" and partial.cursor == source.items[105].id

    source.items.extend([message(now[0], 1), message(now[0] + timedelta(hours=1), 2)])
    now[0] += timedelta(hours=2)
    reopened = SQLiteBackfillStore(path, clock=lambda: now[0])
    reopened.schedule_resume(start=None, end=now[0])
    resumed = reopened.get(1, 99)
    assert resumed.cursor == partial.cursor and resumed.finished_us == partial.finished_us
    assert resumed.started_us > partial.started_us
    assert reopened.progress_snapshot(1, 99, cutoff=NOW - timedelta(days=1)).pages == 1
    source.calls.clear()
    asyncio.run(finish(InitialBackfill(reopened, source), reopened, channel))
    assert [call[0] for call in source.calls] == [
        partial.cursor, source.items[5].id, discord.utils.time_snowflake(now[0], high=True) + 1,
    ]
    actual = messages.recent(1, 99, NOW, now[0])
    assert [row.message_id for row in actual] == [item.id for item in source.items]


def test_failed_schedule_rolls_back_edit_cleanup_and_generation_together(tmp_path):
    _, path, store, _, channel = setup(tmp_path)
    asyncio.run(finish(InitialBackfill(store, Pages()), store, channel))
    ready = store.get(1, 99)
    with sqlite3.connect(path) as connection:
        connection.execute("INSERT INTO pending_edits VALUES (1, 99, 100, 1, 0, 1)")
        connection.execute(
            "CREATE TRIGGER fail_schedule BEFORE INSERT ON coverage_recheck "
            "BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END"
        )
    with pytest.raises(BackfillError):
        store.schedule_resume(start=None, end=NOW + timedelta(hours=1))
    assert store.get(1, 99) == ready
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT message_id FROM pending_edits").fetchall() == [(100,)]
