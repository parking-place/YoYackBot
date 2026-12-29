"""Bounded Gateway catch-up through READY, including delayed login and replay."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
import pytest
from test_p2_backfill import NOW, Pages, finish, message
from test_resume_gateway import connected

from yoyackbot.backfill import BackfillError
from yoyackbot.discord import YoYackClient
from yoyackbot.edit_store import next_edit


def test_boot_waits_for_ready_and_reads_only_since_last_healthy_checkpoint(tmp_path):
    async def scenario():
        previous, clock, channel, old = await connected(tmp_path)
        await previous.on_resumed()
        store = previous.backfill_store
        await finish(previous.initial_backfill, store, channel)
        checkpoint = clock[0] = NOW + timedelta(days=2)
        await previous._checkpoint_live()
        await previous.close()
        client = YoYackClient(
            watch_store=store.watches, message_store=previous.message_store,
            settings=previous.settings, clock=lambda: clock[0],
        )
        client.tree.sync = AsyncMock(return_value=[])
        client._supervise_backfill = AsyncMock()
        client._diet_loop = AsyncMock()
        try:
            clock[0] += timedelta(hours=4)
            await client.setup_hook()
            assert not client.cache_available() and store.get(1, 99).ready
            during_login = message(clock[0] + timedelta(seconds=3), 1)
            clock[0] += timedelta(seconds=5)
            source = Pages([*old, during_login])
            client.initial_backfill.source = source
            await client.on_ready()
            await finish(client.initial_backfill, store, channel)
            lower = discord.utils.time_snowflake(checkpoint - timedelta(seconds=60)) - 1
            upper = discord.utils.time_snowflake(clock[0], high=True) + 1
            assert source.calls == [(upper, lower, 100)]
            assert client.message_store.recent(1, 99, checkpoint, clock[0])[0].message_id == during_login.id
            # Let the real worker run several idle iterations. No more History is requested.
            idle = AsyncMock(side_effect=[None, None, asyncio.CancelledError])
            with patch("asyncio.sleep", idle), pytest.raises(asyncio.CancelledError):
                await client._backfill_loop()
            assert len(source.calls) == 1
        finally:
            await client.close()

    asyncio.run(scenario())


def test_checkpoint_only_while_live_and_healthy(tmp_path, caplog):
    async def scenario():
        client, clock, channel, _ = await connected(tmp_path)
        store = client.backfill_store
        try:
            with patch.object(store, "checkpoint", wraps=store.checkpoint) as write:
                await client._checkpoint_live()
                await client.on_resumed()
                await finish(client.initial_backfill, store, channel)
                clock[0] += timedelta(minutes=5)
                async with client._cache_writes:
                    await client._checkpoint_live()
                client._cache_write_failed = True
                await client._checkpoint_live()
                client._cache_write_failed = False
                client._cache_recheck_pending = True
                await client._checkpoint_live()
                client._cache_recheck_pending = False
                write.assert_not_called()
                write.side_effect = BackfillError("private failure detail")
                await client._checkpoint_live()
                assert "gateway_checkpoint_failed" in caplog.text and "private failure" not in caplog.text
                write.side_effect = None
                await client._checkpoint_live()
                assert store.get(1, 99).verified_us == int(clock[0].timestamp() * 1e6)
        finally:
            await client.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("wait_for_writer", [True, False])
def test_fresh_edit_queued_during_resume_survives_cleanup_of_old_session(tmp_path, wait_for_writer):
    async def scenario():
        client, clock, _, old = await connected(tmp_path)
        tasks = []

        async def new_event():
            tasks.append(asyncio.create_task(client.on_raw_message_edit(SimpleNamespace(
                guild_id=1, channel_id=99, message_id=old[0].id, data={"content": "live"},
            ))))
            await asyncio.sleep(0)

        try:
            if wait_for_writer:
                async with client._cache_writes:
                    resume = asyncio.create_task(client.on_resumed())
                    await asyncio.sleep(0)
                    await new_event()
                await resume
            else:
                client._resume_accessible_backfills = new_event
                await client.on_resumed()
            await asyncio.gather(*tasks)
            clock[0] += timedelta(seconds=2)
            assert next_edit(client.message_store).message_id == old[0].id
        finally:
            await client.close()

    asyncio.run(scenario())
