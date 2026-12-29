"""T144e-P1-B: one uncertain edit only stops requests using that message."""

import asyncio
import sqlite3
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from test_p2_cache_workflow import NOW, collect, request, row, runtime

from yoyackbot.cache_collector import SelectionNotReady
from yoyackbot.collection_status import collection_lines, not_ready_detail
from yoyackbot.domain import RequestKind, SummaryResult
from yoyackbot.edit_store import next_edit, retry_edit
from yoyackbot.idiom import IdiomResult
from yoyackbot.state import ChannelStatus


def uncertain(context, message_id=100):
    context.messages.update_content(
        1, 2, message_id, "확인되지 않은 합성 수정", edited_at=None, cached_at=NOW,
    )


def progress(context):
    return context.workflow.collector.backfills.progress_snapshot(
        1, 2, cutoff=NOW - timedelta(days=30),
    )


def test_pending_edit_checks_selected_ids_after_count_anchor_and_trigger_filters(
    tmp_path, monkeypatch,
):
    monkeypatch.setattr("yoyackbot.cache_collector.EDIT_WAIT_SECONDS", 0)
    async def scenario():
        context = runtime(tmp_path, monkeypatch)
        for message_id in (100, 101):
            context.messages.upsert(row(message_id), cached_at=NOW)
        before = progress(context)
        uncertain(context)
        after = progress(context)
        assert after.state == before.state and after.pages == before.pages
        assert after.pending_edits == 1 and not after.recheck_pending
        assert await context.workflow.collector.ready(1, 2)
        status = "\n".join(collection_lines(after, now=NOW, cache_available=True, worker="running"))
        assert "수정" in status and "1건" in status and "연결이 끊긴" not in status
        assert "합성" not in status
        with pytest.raises(SelectionNotReady):
            await collect(context)
        base = request()
        for selected in (
            request(kind=RequestKind.COUNT, count=1),
            replace(base, requested_range=replace(base.requested_range, trigger_message_id=100)),
            replace(base, requested_range=replace(
                base.requested_range, start=row().created_at, anchor_message_id=101,
            )),
        ):
            result = await collect(context, selected)
            assert [message.message_id for message in result.messages] == [101]

    asyncio.run(scenario())


def test_pending_selection_reloads_after_delete_before_model(tmp_path, monkeypatch):
    async def scenario():
        context = runtime(tmp_path, monkeypatch)
        for message_id in (100, 101):
            context.messages.upsert(row(message_id), cached_at=NOW)
        uncertain(context, 101)
        original = context.workflow.collector._select
        calls = 0

        async def select(*args):
            nonlocal calls
            calls += 1
            if calls == 2:
                context.messages.delete_many(1, 2, {101})
            return await original(*args)

        monkeypatch.setattr("yoyackbot.cache_collector.EDIT_WAIT_SECONDS", 0)
        monkeypatch.setattr(context.workflow.collector, "_select", select)
        result = await collect(context, request(kind=RequestKind.COUNT, count=1))
        assert calls == 2
        assert [message.message_id for message in result.messages] == [100]

    asyncio.run(scenario())


def test_failed_live_check_unblocks_the_same_selection_without_history(tmp_path, monkeypatch):
    context = runtime(tmp_path, monkeypatch)
    context.messages.upsert(row(), cached_at=NOW)
    uncertain(context)
    for seconds in (2, 2, 4):
        context.clock.now += timedelta(seconds=seconds)
        check = next_edit(context.messages)
        assert check is not None
        assert retry_edit(context.messages, check) == ("exhausted" if seconds == 4 else "retry")
    assert asyncio.run(collect(context)).messages[0].content == row().content
    snapshot = progress(context)
    assert not snapshot.recheck_pending and snapshot.pending_edits == 0


def test_reconnect_discards_legacy_fallback_and_live_checks_together(tmp_path, monkeypatch):
    context = runtime(tmp_path, monkeypatch)
    context.messages.upsert(row(), cached_at=NOW)
    uncertain(context)
    with sqlite3.connect(context.path) as connection:
        connection.execute(
            "INSERT INTO pending_edits(guild_id, channel_id, message_id, due_us, attempts, "
            "observed_us) VALUES (1, 2, 0, 1, 0, 1)"
        )
    context.workflow.collector.backfills.schedule_resume(start=NOW, end=NOW + timedelta(seconds=3))
    with sqlite3.connect(context.path) as connection:
        assert not connection.execute("SELECT 1 FROM pending_edits").fetchall()
    state = progress(context)
    assert state.recheck_pending and state.pending_edits == 0
    assert state.state.phase == "overlap"
    detail = not_ready_detail(state, now=NOW, cache_available=True, worker="running")
    assert "새" in detail and "대조" not in detail and "수정" not in detail


async def run(context, command, notice):
    if command == "summarize":
        await context.workflow.run(request(), context.channel, context.lease, notice)
    elif command == "idiom":
        await context.workflow.run_idiom(
            1, context.channel, context.lease, notice, accepted_at=NOW, trigger_message_id=None,
        )
    else:
        await context.workflow.run_self_roast(
            1, context.channel, 3, context.lease, notice, accepted_at=NOW,
        )


@pytest.mark.parametrize("command", ["summarize", "idiom", "self_roast"])
@pytest.mark.parametrize("change", ["pending", "edited", "deleted"])
def test_all_commands_stop_before_model_or_post_when_input_is_uncertain_or_stale(
    tmp_path, monkeypatch, command, change,
):
    monkeypatch.setattr("yoyackbot.cache_collector.EDIT_WAIT_SECONDS", 0)
    async def scenario():
        context = runtime(tmp_path, monkeypatch)
        for message_id in range(100, 104):
            context.messages.upsert(row(message_id), cached_at=NOW)
        notice = AsyncMock()
        if change == "pending":
            uncertain(context)

        async def answer(*_args, **_kwargs):
            if change == "edited":
                # Resolve an uncertain edit between polling ticks. No marker remains.
                uncertain(context)
                context.messages.update_content(
                    1, 2, 100, "수정된 대화", edited_at=NOW, cached_at=NOW,
                )
            elif change == "deleted":
                context.messages.delete_many(1, 2, {100})
            return {
                "summarize": SummaryResult("합성 결과", "synthetic", 4),
                "idiom": IdiomResult("작심삼일", 2, 4, 0, "idiom", 4),
                "self_roast": "점심 메뉴 고르다가 저녁이 왔소.",
            }[command]

        model = AsyncMock(side_effect=answer)
        setattr(context.engine, command, model)
        await run(context, command, notice)
        assert model.await_count == (0 if change == "pending" else 1)
        assert progress(context).pending_edits == (1 if change == "pending" else 0)
        context.channel.send.assert_not_awaited()
        notice.assert_awaited_once()
        text = notice.await_args.args[0]
        assert ("확인 중" if change == "pending" else "삭제") in text
        assert "연결" not in text and "합성" not in text
        assert await context.workflow.states.status(1, 2) is ChannelStatus.IDLE
        assert not context.workflow._roasted

    asyncio.run(scenario())


def test_observation_refresh_and_unselected_edit_do_not_cancel_publication(tmp_path, monkeypatch):
    async def scenario():
        context = runtime(tmp_path, monkeypatch)
        for message_id in (100, 101):
            context.messages.upsert(row(message_id), cached_at=NOW)

        async def answer(*_args, **_kwargs):
            uncertain(context)
            context.messages.update_content(
                1, 2, 101, row(101).content, edited_at=None, cached_at=NOW,
            )
            return SummaryResult("합성 결과", "synthetic", 1)

        context.engine.summarize.side_effect = answer
        await context.workflow.run(
            request(kind=RequestKind.COUNT, count=1), context.channel, context.lease, AsyncMock(),
        )
        context.channel.send.assert_awaited_once()
        assert progress(context).pending_edits == 1

    asyncio.run(scenario())


def test_self_roast_can_use_the_callers_messages_during_other_authors_edit(tmp_path, monkeypatch):
    async def scenario():
        context = runtime(tmp_path, monkeypatch)
        for message_id in (100, 101, 102, 103):
            message = replace(row(message_id), author_id=4) if message_id == 100 else row(message_id)
            context.messages.upsert(message, cached_at=NOW)
        uncertain(context)
        context.engine.self_roast = AsyncMock(return_value="점심 메뉴 고르다가 저녁이 왔소.")
        await run(context, "self_roast", AsyncMock())
        context.channel.send.assert_awaited_once()
        chosen = context.engine.self_roast.await_args.args[0]
        assert [message.message_id for message in chosen] == [101, 102, 103]

    asyncio.run(scenario())
