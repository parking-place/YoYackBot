"""Exercise Gateway dispatch and per-message verification against a real synthetic cache."""

import asyncio
import logging
import sqlite3
from contextlib import asynccontextmanager
from copy import copy
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest
from test_p2_backfill import NOW, Pages, finish, message, setup

from yoyackbot import watch_store
from yoyackbot.config import Settings
from yoyackbot.discord import YoYackClient


@asynccontextmanager
async def watched(tmp_path, monkeypatch, *, ready=True):
    monkeypatch.setattr(
        watch_store, "time", SimpleNamespace(time_ns=lambda: int(NOW.timestamp()) * 10**9),
    )
    clock, path, store, messages, channel = setup(tmp_path)
    channel.fetch_message = AsyncMock()
    settings = Settings.from_environment({
        "DISCORD_BOT_TOKEN": "test-token", "YOYACK_DB_PATH": str(path),
        "YOYACK_INPUT_DIRECTORY": str(tmp_path / "input"),
    })
    monkeypatch.setattr(
        YoYackClient, "_edit_channel",
        lambda self, guild_id, channel_id: channel if (guild_id, channel_id) == (1, 99) else None,
    )
    client = YoYackClient(
        watch_store=store.watches, message_store=messages, settings=settings, clock=lambda: clock[0],
    )
    try:
        client.initial_backfill.source = Pages()
        if ready:
            await finish(client.initial_backfill, store, channel)
        client.ready_event.set()
        original = message(NOW - timedelta(days=15), 1, "🥳")
        original.channel = channel
        await client.on_message(original)
        yield client, clock, original
    finally:
        await client.close()


def event(original, **data):
    return SimpleNamespace(guild_id=1, channel_id=99, message_id=original.id, data=data)


def pending(client):
    with sqlite3.connect(client.message_store.path) as db:
        return db.execute("SELECT COUNT(*) FROM pending_edits").fetchone()[0]


def rows(client):
    return client.message_store.recent(1, 99, NOW - timedelta(days=30), client.clock())


@pytest.mark.parametrize("webhook", [True, False])
def test_emoji_repost_and_original_delete_do_not_trigger_history(tmp_path, monkeypatch, webhook):
    async def scenario():
        async with watched(tmp_path, monkeypatch) as (client, clock, original):
            ready = client.backfill_store.get(1, 99)
            await client.on_raw_message_edit(event(original, embeds=[{}]))
            await client.on_raw_message_edit(event(original, content="🥳", edited_timestamp=None))
            await client.on_message_edit(original, copy(original))
            assert not pending(client)
            enlarged = message(NOW - timedelta(seconds=1), 2, "확대된 이모지")
            enlarged.channel = original.channel
            enlarged.author.bot = not webhook
            enlarged.webhook_id = 3 if webhook else None
            await client.on_message(enlarged)
            await client.on_raw_message_edit(event(enlarged, content="확대본 수정"))
            assert [row.content for row in rows(client)] == ["🥳"]
            assert not pending(client)
            await client.on_raw_message_edit(event(original, content="임시 변경"))
            assert pending(client) == 1
            await client.on_raw_message_delete(event(original))
            await client.on_raw_message_edit(event(original, content="삭제 후 도착"))
            clock[0] += timedelta(seconds=3)
            assert not await client.edit_worker.step()
            assert not rows(client) and not pending(client)
            original.channel.fetch_message.assert_not_awaited()
            assert client.backfill_store.get(1, 99) == ready
            assert not client.message_store.recheck(1, 99)

    asyncio.run(scenario())


def test_raw_and_cached_update_burst_fetches_only_the_old_message(tmp_path, monkeypatch):
    async def scenario():
        async with watched(tmp_path, monkeypatch) as (client, clock, original):
            ready = client.backfill_store.get(1, 99)
            after = copy(original)
            after.content = "미확인 변경"
            for _ in range(3):
                await client.on_raw_message_edit(event(original, content=after.content))
                await client.on_message_edit(original, after)
            clock[0] += timedelta(seconds=1)
            assert pending(client) == 1 and not await client.edit_worker.step()
            assert rows(client)[0].content == "🥳"
            after.content, after.edited_at = "검증한 변경", clock[0]
            original.channel.fetch_message.return_value = after
            clock[0] += timedelta(seconds=2)
            assert await client.edit_worker.step()
            assert not pending(client) and not await client.edit_worker.step()
            original.channel.fetch_message.assert_awaited_once_with(original.id)
            assert rows(client)[0].content == after.content
            assert client.backfill_store.get(1, 99) == ready
            assert not client.message_store.recheck(1, 99)

    asyncio.run(scenario())


def test_emoji_updates_preserve_898_pages_on_a_90000_message_channel(tmp_path, monkeypatch):
    async def scenario():
        async with watched(tmp_path, monkeypatch, ready=False) as (client, clock, original):
            store = client.backfill_store
            cursor = discord.utils.time_snowflake(NOW - timedelta(seconds=89_800))
            # Seed a mid-scan checkpoint directly. No 898-page network simulation is needed.
            with sqlite3.connect(client.message_store.path) as db:
                db.execute(
                    "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<89999) "
                    "INSERT INTO messages (message_id, guild_id, channel_id, author_id, author_name, "
                    "content, created_at_us, cached_at_us) "
                    "SELECT ?-(i*1000<<22), 1, 99, 7, '시험', '합성', ?-i*1000000, ? FROM n",
                    (discord.utils.time_snowflake(NOW), int(NOW.timestamp()) * 10**6,
                     int(NOW.timestamp()) * 10**6),
                )
                db.execute("UPDATE backfill_state SET before_id=?", (cursor,))
                db.execute("UPDATE backfill_progress SET pages=898, last_cursor=?", (cursor,))
            cutoff = NOW - timedelta(days=30)
            before = store.progress_snapshot(1, 99, cutoff=cutoff)
            assert before.stored_messages == 90_000 and before.pages == 898
            assert before.state.phase == "history" and before.state.cursor == cursor
            for _ in range(10):
                await client.on_raw_message_edit(event(original, content=original.content))
            assert not pending(client)
            await client.on_raw_message_edit(event(original, content="확인 필요"))
            assert pending(client) == 1
            original.channel.fetch_message.return_value = original
            clock[0] += timedelta(seconds=3)
            assert await client.edit_worker.step()
            assert not pending(client)
            original.channel.fetch_message.assert_awaited_once_with(original.id)
            assert store.progress_snapshot(1, 99, cutoff=cutoff) == before

    asyncio.run(scenario())


def test_deletion_during_http_fetch_wins_over_late_response(tmp_path, monkeypatch):
    async def scenario():
        async with watched(tmp_path, monkeypatch) as (client, clock, original):
            async def delayed(_message_id):
                await client.on_raw_message_delete(event(original))
                late = copy(original)
                late.content, late.edited_at = "삭제 직전 변경", NOW
                return late

            original.channel.fetch_message.side_effect = delayed
            await client.on_raw_message_edit(event(original, content="미확인 변경"))
            clock[0] += timedelta(seconds=3)
            assert await asyncio.wait_for(client.edit_worker.step(), timeout=5)
            assert not rows(client) and not pending(client)
            assert not client.message_store.recheck(1, 99)

    asyncio.run(scenario())


def test_disconnect_discards_inflight_check_and_replayed_edits(tmp_path, monkeypatch):
    async def scenario():
        async with watched(tmp_path, monkeypatch) as (client, clock, original):
            async def delayed(_message_id):
                await client.on_disconnect()
                response = copy(original)
                response.content, response.edited_at = "늦은 응답", NOW
                return response

            await client.on_raw_message_edit(event(original, content="불확실한 변경"))
            clock[0] += timedelta(seconds=3)
            original.channel.fetch_message.side_effect = delayed
            assert await client.edit_worker.step()
            assert not await client.edit_worker.step()
            await client.on_raw_message_edit(event(
                original, content="재전송", edited_timestamp=clock[0].isoformat(),
            ))
            await client.on_raw_message_delete(event(original))
            await client.on_resumed()
            clock[0] += timedelta(seconds=3)
            assert not pending(client) and not await client.edit_worker.step()
            assert rows(client)[0].content == original.content
            await client.on_raw_message_edit(event(
                original, content="확정", edited_timestamp=clock[0].isoformat(),
            ))
            assert not pending(client) and rows(client)[0].content == "확정"
            original.channel.fetch_message.assert_awaited_once()

    asyncio.run(scenario())


def test_edit_report_only_contains_fixed_categories_and_counts(tmp_path, monkeypatch, caplog):
    async def scenario():
        async with watched(tmp_path, monkeypatch) as (client, _, original):
            caplog.set_level(logging.INFO, logger="yoyackbot.edit_worker")
            for data in ({"webhook_id": "123"}, {"author": {"bot": True}}):
                await client.on_raw_message_edit(event(original, content="비공개", **data))
            await client.on_raw_message_edit(event(original, content=original.content))
            assert not pending(client)
            client.edit_worker.report()
            client.edit_worker.report()
            assert caplog.text.count("edit_checks ") == 1
            assert "ignored_app_update=2" in caplog.text and "same=1" in caplog.text
            assert "비공개" not in caplog.text and original.content not in caplog.text
            assert str(original.id) not in caplog.text

    asyncio.run(scenario())


@pytest.mark.parametrize(("status", "code"), [(403, 50013), (429, 0), (404, 10003), (404, 10008)])
def test_only_unknown_message_confirms_deletion(tmp_path, monkeypatch, caplog, status, code):
    async def scenario():
        async with watched(tmp_path, monkeypatch) as (client, clock, original):
            error = {403: discord.Forbidden, 404: discord.NotFound}.get(status, discord.HTTPException)
            original.channel.fetch_message.side_effect = error(
                SimpleNamespace(status=status, reason="test"), {"code": code, "message": "비공개 오류"},
            )
            await client.on_raw_message_edit(event(original, content="미확인 변경"))
            clock[0] += timedelta(seconds=3)
            assert await client.edit_worker.step()
            assert not await client.edit_worker.step()
            assert pending(client) == (1 if status == 429 else 0)
            if status == 429:
                for wait in (2, 4):
                    clock[0] += timedelta(seconds=wait)
                    assert await client.edit_worker.step()
                assert not pending(client)
                assert original.channel.fetch_message.await_count == 3
            assert [row.content for row in rows(client)] == ([] if code == 10008 else ["🥳"])
            assert not client.message_store.recheck(1, 99)
            assert client.backfill_store.get(1, 99).ready
            assert "비공개 오류" not in caplog.text and "미확인 변경" not in caplog.text

    asyncio.run(scenario())
