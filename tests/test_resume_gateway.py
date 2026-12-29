"""The RESUMED event is a barrier for replay, not a new Gateway session."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_p2_backfill import NOW, Pages, finish, message, setup

from yoyackbot.backfill import BackfillError, summary_ready
from yoyackbot.config import Settings
from yoyackbot.discord import YoYackClient
from yoyackbot.message_store import MessageStoreError


async def connected(tmp_path):
    clock, path, store, messages, channel = setup(tmp_path)
    settings = Settings.from_environment({
        "DISCORD_BOT_TOKEN": "test-token", "YOYACK_DB_PATH": str(path),
        "YOYACK_INPUT_DIRECTORY": str(tmp_path / "input"),
    })
    client = YoYackClient(
        watch_store=store.watches, message_store=messages,
        settings=settings, clock=lambda: clock[0],
    )
    old = [message(NOW - timedelta(days=15), i) for i in range(3)]
    client.initial_backfill.source = Pages(old)
    await finish(client.initial_backfill, store, channel)
    await client.on_ready()
    await client.on_disconnect()
    clock[0] += timedelta(seconds=1)
    return client, clock, channel, old


def test_replay_is_ignored_and_live_events_apply_after_resuming(tmp_path):
    async def scenario():
        client, clock, channel, old = await connected(tmp_path)
        store = client.message_store

        def rows():
            return {r.message_id: r.content for r in store.recent(
                1, 99, NOW - timedelta(days=30), clock[0],
            )}

        async def changes():
            await client.on_raw_message_edit(SimpleNamespace(
                guild_id=1, channel_id=99, message_id=old[0].id,
                data={"content": "updated", "edited_timestamp": clock[0].isoformat()},
            ))
            cached = message(old[0].created_at, 0, "cached")
            cached.channel = channel
            cached.edited_at = clock[0] + timedelta(milliseconds=1)
            await client.on_message_edit(old[0], cached)
            await client.on_raw_message_delete(SimpleNamespace(
                guild_id=1, channel_id=99, message_id=old[1].id,
            ))
            await client.on_raw_bulk_message_delete(SimpleNamespace(
                guild_id=1, channel_id=99, message_ids={old[2].id},
            ))

        try:
            original = rows()
            assert len(original) == 3
            await changes()
            assert rows() == original
            missed = message(NOW + timedelta(milliseconds=500), 4, "new")
            client.initial_backfill.source = Pages([missed])
            await client.on_resumed()
            state = client.backfill_store.get(1, 99)
            assert state.phase == "overlap" and not summary_ready(state)
            await finish(client.initial_backfill, client.backfill_store, channel)
            assert rows() == {**original, missed.id: "new"}
            await changes()
            assert rows() == {old[0].id: "cached", missed.id: "new"}
        finally:
            await client.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("cause", ["long", "backwards", "ready", "nested", "write", "reserve"])
def test_recovery_uses_arrivals_even_after_long_disconnect_or_retry(tmp_path, monkeypatch, cause):
    async def scenario():
        client, clock, channel, old = await connected(tmp_path)
        store = client.backfill_store
        try:
            if cause == "long":
                clock[0] = NOW + timedelta(seconds=61)
            elif cause == "backwards":
                clock[0] = NOW - timedelta(seconds=1)
            elif cause == "nested":
                await client.on_disconnect()
            elif cause == "write":
                await client.on_resumed()
                await finish(client.initial_backfill, store, channel)

                def fail(*args):
                    raise MessageStoreError("synthetic delete error")

                monkeypatch.setattr(client.message_store, "delete_many", fail)
                await client.on_raw_message_delete(SimpleNamespace(
                    guild_id=1, channel_id=99, message_id=old[0].id,
                ))
                assert client._cache_write_failed
                await client.on_disconnect()
            elif cause == "reserve":
                schedule = store.schedule_resume

                def fail_reservation(**kwargs):
                    raise BackfillError("synthetic reservation error")

                monkeypatch.setattr(store, "schedule_resume", fail_reservation)
            if cause == "ready":
                await client.on_ready()
            else:
                await client.on_resumed()
            if cause == "reserve":
                assert not client.cache_available()
                monkeypatch.setattr(store, "schedule_resume", schedule)
                assert await client._schedule_backfill_gap(client._disconnected_at)
            state = store.get(1, 99)
            assert state.phase == "overlap" and not summary_ready(state)
            earliest = min(NOW, clock[0]) - timedelta(seconds=60)
            assert state.overlap_start_us >= int(earliest.timestamp() * 1e6)
        finally:
            await client.close()

    asyncio.run(scenario())


def test_new_disconnect_during_permission_check_keeps_cache_closed(tmp_path):
    async def scenario():
        client, _, _, _ = await connected(tmp_path)
        try:
            client._resume_accessible_backfills = AsyncMock(side_effect=client.on_disconnect)
            await client.on_resumed()
            assert not client.ready_event.is_set()
            assert not client.cache_available()
        finally:
            await client.close()

    asyncio.run(scenario())


def test_worker_woken_by_a_lost_connection_waits_for_next_resume(tmp_path):
    async def scenario():
        client, _, _, _ = await connected(tmp_path)
        worker = asyncio.create_task(client._backfill_loop())
        try:
            await asyncio.sleep(0)
            client.ready_event.set()
            await client.on_disconnect()
            await asyncio.sleep(0)
            assert client.collection_worker == "waiting"
            assert not client.cache_available() and not worker.done()
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
            await client.close()

    asyncio.run(scenario())
