"""Summary fallback keeps a verified, recent suffix of the original request."""

import asyncio
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock, call
from zoneinfo import ZoneInfo

import pytest
from test_p3_input_budget import NOW, fill, runtime
from test_p130_rating_judge import Runner

from yoyackbot.codex_engine import CodexSummaryEngine
from yoyackbot.domain import (
    MessageRecord,
    RangeRequest,
    RequestKind,
    SummaryMode,
    SummaryRequest,
    SummaryResult,
)
from yoyackbot.input_files import (
    MIN_MESSAGE_LINE_BYTES,
    ConversationTooLarge,
    serialize_conversation,
)
from yoyackbot.message_store import READ_BATCH_ROWS
from yoyackbot.parser import OptionKind
from yoyackbot.scope import RangeScope, busy_notice, shortened_notice, start_notice
from yoyackbot.state import ChannelStatus
from yoyackbot.summary_format import range_header
from yoyackbot.workflow import INPUT_TOO_LARGE_NOTICE

HOURS = RangeScope(OptionKind.HOURS, 8)
KST = ZoneInfo("Asia/Seoul")


def time_request(end=NOW):
    period = RangeRequest(RequestKind.TIME, end, start=end - timedelta(hours=8))
    return SummaryRequest(1, 2, 3, period, scope=HOURS)


def rows(ages, *, end=NOW, length=100):
    return [
        MessageRecord(i, 1, 2, 7, "합성 화자", f"{i}" + "x" * length, end - age)
        for i, age in enumerate(ages, 1)
    ]


def cache(context, messages):
    for message in messages:
        context.workflow.collector.messages.upsert(message, cached_at=NOW)


def size(messages, note=None):
    return len(serialize_conversation(
        messages, channel_name="합성 채널", range_label="선택한 대화", trigger_message_id=None,
        max_bytes=500_000, request_note=note, number_messages=True,
    ))


def test_large_cache_read_keeps_whole_hours_and_corrects_active_and_posted_ranges(
    tmp_path, monkeypatch,
):
    async def scenario():
        end = NOW - timedelta(minutes=12)
        req = time_request(end)
        req = replace(req, mode=SummaryMode.DETAILED, request_note="점잖게",
                      requested_range=replace(req.requested_range, trigger_message_id=9))
        history = rows([timedelta(hours=h) for h in range(8, 0, -1)], end=end, length=256)
        target = history[-3:]
        budget = size(target, req.request_note)
        assert sum(len(row.content) for row in history) > budget
        context = runtime(tmp_path, monkeypatch, max_bytes=budget)
        cache(context, [
            *history,
            replace(history[-1], message_id=9, created_at=end - timedelta(seconds=1)),
            replace(history[-1], message_id=10, created_at=end),
            replace(history[-1], message_id=11, created_at=NOW - timedelta(minutes=1)),
        ])
        events = []
        duplicate = AsyncMock()

        async def notice(text):
            events.append(text)

        async def summarize(messages, **_kwargs):
            events.append("model")
            await context.workflow.run(time_request(), context.channel, context.lease, duplicate)
            return SummaryResult("### 주제\n논의를 정리했소.", "fake", len(messages),
                                 topic_starts=(messages[0].message_id,))

        context.engine.summarize.side_effect = summarize
        await context.workflow.run(req, context.channel, context.lease, notice)
        actual = RangeScope(OptionKind.HOURS, 3)
        assert events == [start_notice(HOURS, req.mode), shortened_notice(actual, req.mode), "model"]
        duplicate.assert_awaited_once_with(busy_notice(actual, req.mode))
        context.engine.summarize.assert_awaited_once()
        args, kwargs = context.engine.summarize.await_args
        assert [m.message_id for m in args[0]] == [6, 7, 8]
        assert kwargs["mode"] is req.mode and kwargs["request_note"] == req.request_note
        assert kwargs["trigger_message_id"] == 9
        context.channel.send.assert_awaited_once()
        posted = context.channel.send.await_args.args[0]
        selected = replace(req.requested_range, start=end - timedelta(hours=3))
        assert posted.startswith(range_header(selected, target, KST, posted_at=NOW))
        assert "https://discord.com/channels/1/2/6)" in posted
        assert await context.workflow.states.status(1, 2) is ChannelStatus.COOLDOWN

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", [RequestKind.TIME, RequestKind.COUNT])
def test_jsonl_overflow_is_resolved_before_the_only_model_call(tmp_path, monkeypatch, kind):
    # The oldest message is just outside 40 minutes. 41 minutes would be too large.
    history = rows([timedelta(minutes=40, seconds=30), timedelta(minutes=20), timedelta(minutes=1)])
    note = "평가 빼줘"
    budget = size(history[-2:], note)
    assert max(sum(len(r.content) for r in history), len(history) * MIN_MESSAGE_LINE_BYTES) <= budget
    assert size(history, note) > budget
    runner = Runner(["### 논의 [[start:1]]\n의견을 모았소."])
    context = runtime(tmp_path, monkeypatch, max_bytes=budget,
                      engine=lambda settings: CodexSummaryEngine(settings, runner))
    cache(context, history)
    if kind is RequestKind.TIME:
        period = time_request().requested_range
        expected = RangeScope(OptionKind.MINUTES, 40)
    else:
        period = RangeRequest(kind, NOW, count=3)
        expected = RangeScope(OptionKind.COUNT, 2)
    req = SummaryRequest(1, 2, 3, period, request_note=note)
    notices = AsyncMock()
    asyncio.run(context.workflow.run(req, context.channel, context.lease, notices))
    notices.assert_awaited_once_with(shortened_notice(expected, req.mode))
    assert runner.kinds == ["summary"]
    records = runner.calls[0][1]
    assert records[0]["request_note"] == note
    assert [(r["n"], r["body"]) for r in records[1:]] == [
        (1, history[1].content), (2, history[2].content),
    ]
    context.channel.send.assert_awaited_once()
    assert "https://discord.com/channels/1/2/2)" in context.channel.send.await_args.args[0]


def test_subminute_burst_uses_newest_messages(tmp_path, monkeypatch):
    history = rows([timedelta(seconds=s) for s in (45, 20, 5)])
    req = time_request()
    context = runtime(tmp_path, monkeypatch, max_bytes=size(history[-2:]))
    cache(context, history)
    notices = AsyncMock()
    asyncio.run(context.workflow.run(req, context.channel, context.lease, notices))
    assert notices.await_args_list == [
        call(start_notice(HOURS, req.mode)),
        call(shortened_notice(RangeScope(OptionKind.COUNT, 2), req.mode)),
    ]
    context.engine.summarize.assert_awaited_once()
    assert [r.message_id for r in context.engine.summarize.await_args.args[0]] == [2, 3]
    context.channel.send.assert_awaited_once()


def test_oversized_newest_message_cannot_be_skipped_to_fit_an_older_one(tmp_path, monkeypatch):
    history = rows([timedelta(minutes=m) for m in (120, 10)])
    history[-1] = replace(history[-1], content="너무 길어요" * 100)
    context = runtime(tmp_path, monkeypatch, max_bytes=size(history[:1]))
    cache(context, history)
    notices = AsyncMock()
    req = time_request()
    asyncio.run(context.workflow.run(req, context.channel, context.lease, notices))
    assert notices.await_args_list == [call(start_notice(HOURS, req.mode)), call(INPUT_TOO_LARGE_NOTICE)]
    context.engine.summarize.assert_not_awaited()
    context.channel.send.assert_not_awaited()


def test_full_range_on_the_exact_limit_has_no_second_notice(tmp_path, monkeypatch):
    history = rows([timedelta(hours=h) for h in (8, 4, 1)])
    context = runtime(tmp_path, monkeypatch, max_bytes=size(history))
    cache(context, history)
    req = time_request()
    notices = AsyncMock()
    asyncio.run(context.workflow.run(req, context.channel, context.lease, notices))
    notices.assert_awaited_once_with(start_notice(HOURS, req.mode))
    assert [r.message_id for r in context.engine.summarize.await_args.args[0]] == [1, 2, 3]
    context.channel.send.assert_awaited_once()


@pytest.mark.parametrize("total", [4_000, 50_000])
def test_large_history_uses_one_bounded_read_and_a_single_model_job(tmp_path, monkeypatch, total):
    budget = 500_000
    context = runtime(tmp_path, monkeypatch, max_bytes=budget)
    fill(context.path, total)
    store = context.workflow.collector.messages
    original = store.latest
    reads = []

    def measured(*args, **kwargs):
        batches = []
        rows_read = original(*args, **kwargs, on_rows=batches.append)
        reads.append(sum(batches))
        return rows_read

    monkeypatch.setattr(store, "latest", measured)
    notices = AsyncMock()
    asyncio.run(context.workflow.run(time_request(), context.channel, context.lease, notices))
    assert len(reads) == 1 and reads[0] <= budget // 256 + READ_BATCH_ROWS
    context.engine.summarize.assert_awaited_once()
    selected = context.engine.summarize.await_args.args[0]
    assert selected[-1].message_id == total and size(selected) <= budget
    if total == 4_000:
        scope, wider = RangeScope(OptionKind.HOURS, 5), timedelta(hours=6)
    else:
        scope, wider = RangeScope(OptionKind.MINUTES, 28), timedelta(minutes=29)
    assert notices.await_args_list[-1] == call(shortened_notice(scope, SummaryMode.SHORT))
    assert len(selected) == (1_000 if total == 4_000 else 1_166)
    with pytest.raises(ConversationTooLarge):
        size(store.recent(1, 2, NOW - wider, NOW))
    context.channel.send.assert_awaited_once()


def test_reply_anchor_and_same_time_rows_cannot_expand_the_selected_range(tmp_path, monkeypatch):
    req = time_request()
    history = rows([timedelta(hours=8)] * 4)
    req = replace(req, requested_range=replace(req.requested_range, anchor_message_id=2))
    context = runtime(tmp_path, monkeypatch, max_bytes=size(history[-2:]))
    cache(context, history)
    notices = AsyncMock()
    asyncio.run(context.workflow.run(req, context.channel, context.lease, notices))
    assert notices.await_args_list[-1] == call(shortened_notice(
        RangeScope(OptionKind.COUNT, 2), req.mode,
    ))
    assert [m.message_id for m in context.engine.summarize.await_args.args[0]] == [3, 4]


@pytest.mark.parametrize("failure", ["send", "delete"])
def test_failed_adjustment_or_changed_selection_stops_before_model(tmp_path, monkeypatch, failure):
    async def scenario():
        history = rows([timedelta(hours=h) for h in (3, 2, 1)])
        context = runtime(tmp_path, monkeypatch, max_bytes=size(history[-2:]))
        cache(context, history)
        req = time_request()
        sent = []

        async def notice(text):
            sent.append(text)
            if len(sent) == 2:
                if failure == "send":
                    raise OSError("synthetic notice failure")
                context.workflow.collector.messages.delete_many(1, 2, {3})

        await context.workflow.run(req, context.channel, context.lease, notice)
        assert sent[:2] == [start_notice(HOURS, req.mode),
                            shortened_notice(RangeScope(OptionKind.HOURS, 2), req.mode)]
        if failure == "send":
            assert len(sent) == 2
        context.engine.summarize.assert_not_awaited()
        context.channel.send.assert_not_awaited()
        assert await context.workflow.states.status(1, 2) is ChannelStatus.IDLE

    asyncio.run(scenario())
