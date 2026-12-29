"""Gateway recovery adds missing arrivals and reuses completed pages."""

import asyncio
import sqlite3
from datetime import timedelta
from types import SimpleNamespace

import discord
import pytest
from test_p2_backfill import NOW, Pages, finish, message, setup

from yoyackbot import watch_store
from yoyackbot.backfill import InitialBackfill, summary_ready


@pytest.fixture
def cache(tmp_path, monkeypatch):
    # First-watch generations come from the wall clock, unlike the injected worker clock.
    clock = SimpleNamespace(time_ns=lambda: int(NOW.timestamp()) * 1_000_000_000)
    monkeypatch.setattr(watch_store, "time", clock)
    return setup(tmp_path)


def test_resume_only_inserts_arrivals_inside_the_gap_and_its_safety_margin(cache):
    now, _, store, messages, channel = cache
    start = NOW + timedelta(seconds=10)
    lower = start - timedelta(seconds=60)
    older = [message(lower - timedelta(seconds=i), i) for i in range(1, 206)]
    edited = message(lower, 1)
    deleted = message(lower + timedelta(seconds=1), 2)
    source = Pages([*older, edited, deleted])
    worker = InitialBackfill(store, source)
    asyncio.run(finish(worker, store, channel))
    original = messages.recent(1, 99, NOW - timedelta(days=1), NOW)
    previous = store.get(1, 99)
    source.calls.clear()

    now[0] = start + timedelta(seconds=1)
    edited.content, edited.edited_at = "수정 후", start
    arrival = message(start + timedelta(milliseconds=500), 3)
    source.items = [*older, edited, arrival]
    assert store.schedule_resume(start=start, end=now[0]) == 1
    pending = store.get(1, 99)
    assert pending.phase == "overlap" and pending.started_us > previous.started_us
    assert not summary_ready(pending)
    assert asyncio.run(worker.step(channel, pending))
    assert len(source.calls) == 1
    assert source.calls[0][1:] == (discord.utils.time_snowflake(lower) - 1, 100)
    ready, _, recheck = store.readiness_snapshot(1, 99, cutoff=now[0] - timedelta(days=30))
    assert summary_ready(ready) and not recheck
    rows = messages.recent(1, 99, NOW - timedelta(days=1), now[0])
    assert [row.message_id for row in rows] == [item.id for item in reversed(older)] + [
        edited.id, deleted.id, arrival.id,
    ]
    assert rows[:-1] == original


def test_resume_reads_a_busy_gap_to_exhaustion_before_accepting_summaries(cache):
    now, _, store, messages, channel = cache
    source = Pages()
    worker = InitialBackfill(store, source)
    asyncio.run(finish(worker, store, channel))
    source.calls.clear()
    now[0] += timedelta(seconds=2)
    source.items = [message(NOW + timedelta(seconds=1), i) for i in range(101)]
    store.schedule_resume(start=NOW, end=now[0])
    assert asyncio.run(worker.step(channel, store.get(1, 99)))
    assert not summary_ready(store.get(1, 99))
    assert asyncio.run(worker.step(channel, store.get(1, 99)))
    assert summary_ready(store.get(1, 99)) and len(source.calls) == 2
    assert [row.message_id for row in messages.recent(1, 99, NOW, now[0])] == [
        item.id for item in source.items
    ]


def test_resume_during_overlap_keeps_both_gaps_and_rejects_the_old_response(cache):
    now, _, store, messages, channel = cache
    source = Pages()
    worker = InitialBackfill(store, source)
    asyncio.run(finish(worker, store, channel))
    first = message(NOW + timedelta(seconds=1), 1)
    source.items.append(first)
    now[0] = NOW + timedelta(seconds=2)
    store.schedule_resume(start=NOW, end=now[0])
    stale = store.get(1, 99)
    start = NOW + timedelta(minutes=3)
    second = message(start + timedelta(seconds=1), 2)
    source.items.append(second)
    now[0] = start + timedelta(seconds=2)
    store.schedule_resume(start=start, end=now[0])
    current = store.get(1, 99)
    assert current.started_us > stale.started_us and current.phase == "overlap"
    assert not asyncio.run(worker.step(channel, stale))
    assert messages.recent(1, 99, NOW, now[0]) == []
    assert asyncio.run(worker.step(channel, current))
    assert summary_ready(store.get(1, 99))
    assert [row.message_id for row in messages.recent(1, 99, NOW, now[0])] == [
        first.id, second.id,
    ]


@pytest.mark.parametrize("first_watch", [True, False])
def test_resume_keeps_history_cursor_and_catches_up_after_the_last_page(cache, first_watch):
    now, _, store, messages, channel = cache
    if first_watch:
        store.watches.replace(1, frozenset())
        store.watches.replace(1, frozenset({99}))
        assert store.record_notice(store.get(1, 99), ready=False, message_id=123)
    older = message(NOW - timedelta(days=2), 1)
    newer = message(NOW - timedelta(days=1), 2)
    source = Pages([older, newer])
    worker = InitialBackfill(store, source, page_size=1)
    assert asyncio.run(worker.step(channel, store.get(1, 99)))
    partial = store.get(1, 99)
    assert partial.phase == "history" and partial.cursor == newer.id
    now[0] += timedelta(minutes=5)
    arrival = message(now[0] - timedelta(seconds=1), 3)
    source.items.append(arrival)
    store.schedule_resume(start=now[0] - timedelta(seconds=2), end=now[0])
    resumed = store.get(1, 99)
    assert resumed.phase == "history" and resumed.cursor == partial.cursor
    assert store.progress_snapshot(1, 99, cutoff=now[0] - timedelta(days=30)).pages == 1
    asyncio.run(finish(worker, store, channel))
    assert source.calls[1][0] == newer.id
    assert [row.message_id for row in messages.recent(
        1, 99, NOW - timedelta(days=3), now[0],
    )] == [older.id, newer.id, arrival.id]
    completed = store.get(1, 99)
    if first_watch:
        assert completed.started_notice_id == 123 and not summary_ready(completed)
        assert store.record_notice(completed, ready=True, message_id=456)
    assert summary_ready(store.get(1, 99))


@pytest.mark.parametrize("schedule", [True, False])
def test_legacy_recheck_marker_does_not_trigger_a_full_sweep(cache, schedule):
    now, path, store, messages, channel = cache
    old = message(NOW - timedelta(days=10), 1)
    source = Pages([old])
    worker = InitialBackfill(store, source)
    asyncio.run(finish(worker, store, channel))
    # An older writer can leave a pending marker alongside a ready state.
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO coverage_recheck VALUES (1, 99, ?, ?, 'unknown_edit_timestamp')",
            (int(old.created_at.timestamp()) * 1_000_000, int(NOW.timestamp()) * 1_000_000),
        )
    source.items.clear()
    source.calls.clear()
    now[0] += timedelta(seconds=1)
    if schedule:
        store.schedule_resume(start=NOW, end=now[0])
    pending, = store.pending(now[0])
    assert pending.phase == "overlap"
    asyncio.run(finish(worker, store, channel))
    assert source.calls[0][1] == discord.utils.time_snowflake(NOW - timedelta(seconds=60)) - 1
    assert [m.message_id for m in messages.recent(1, 99, NOW - timedelta(days=30), now[0])] == [
        old.id,
    ]


def test_resume_respects_blocks_and_backoff(cache):
    now, _, store, _, _ = cache
    store.watches.replace(1, frozenset({99, 100}))
    assert store.block(store.get(1, 99), reason="permission")
    wake = NOW + timedelta(minutes=1)
    store.defer(store.get(1, 100), until=wake)
    now[0] += timedelta(seconds=1)
    store.schedule_resume(start=NOW, end=now[0])
    assert store.pending(now[0]) == ()
    assert store.get(1, 99).blocked_reason == "permission"
    assert [state.channel_id for state in store.pending(wake)] == [100]
