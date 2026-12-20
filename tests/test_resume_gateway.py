"""The RESUMED event is a barrier for replay, not a new Gateway session."""

import asyncio
from datetime import timedelta
from threading import Event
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


def test_resume_waits_for_old_edit_and_delete_replay_then_repairs_only_recent_gap(
    tmp_path, monkeypatch,
):
    async def scenario():
        client, clock, channel, old = await connected(tmp_path)
        store = client.message_store
        started = asyncio.Event()
        release = Event()
        loop = asyncio.get_running_loop()
        original = store.update_content

        def slow_edit(*args, **kwargs):
            loop.call_soon_threadsafe(started.set)
            assert release.wait(5)
            return original(*args, **kwargs)

        monkeypatch.setattr(store, "update_content", slow_edit)
        try:
            edit = asyncio.create_task(client.on_raw_message_edit(SimpleNamespace(
                guild_id=1, channel_id=99, message_id=old[0].id,
                data={"content": "replayed", "edited_timestamp": NOW.isoformat()},
            )))
            await asyncio.wait_for(started.wait(), 3)
            deletion = asyncio.create_task(client.on_raw_bulk_message_delete(SimpleNamespace(
                guild_id=1, channel_id=99, message_ids={m.id for m in old[1:]},
            )))
            resumed = asyncio.create_task(client.on_resumed())
            await asyncio.sleep(0)
            assert not client.cache_available() and not resumed.done()
            release.set()
            await asyncio.gather(edit, deletion, resumed)
            state = client.backfill_store.get(1, 99)
            assert state.phase == "overlap" and not summary_ready(state)
            await client.initial_backfill.step(channel, state)
            assert summary_ready(client.backfill_store.get(1, 99))
            rows = store.recent(1, 99, NOW - timedelta(days=30), clock[0])
            assert [row.content for row in rows] == ["replayed"]
        finally:
            release.set()
            await client.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("cause", ["long", "backwards", "ready", "nested", "write", "reserve"])
def test_untrusted_recovery_uses_full_retention(tmp_path, monkeypatch, cause):
    async def scenario():
        client, clock, _, old = await connected(tmp_path)
        store = client.backfill_store
        try:
            if cause == "long":
                clock[0] = NOW + timedelta(seconds=61)
            elif cause == "backwards":
                clock[0] = NOW - timedelta(seconds=1)
            elif cause == "nested":
                await client.on_disconnect()
            elif cause == "write":
                def fail(*args):
                    raise MessageStoreError("synthetic delete error")

                monkeypatch.setattr(client.message_store, "delete_many", fail)
                await client.on_raw_message_delete(SimpleNamespace(
                    guild_id=1, channel_id=99, message_id=old[0].id,
                ))
            elif cause == "reserve":
                def fail_reservation(**kwargs):
                    raise BackfillError("synthetic reservation error")

                monkeypatch.setattr(store, "schedule_resume", fail_reservation)
            if cause == "ready":
                await client.on_ready()
            else:
                await client.on_resumed()
            if cause == "reserve":
                assert not client.cache_available()
                await client._schedule_backfill_gap(client._disconnected_at)
            state = store.get(1, 99)
            assert state.phase == "history" and not summary_ready(state)
            assert state.cutoff_us == int((clock[0] - timedelta(days=30)).timestamp() * 1e6)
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
