"""Current Guild names are a per-summary view of the verified cache."""

import asyncio
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from rating_fakes import candidates
from test_p3_input_budget import NOW, request, runtime
from test_p130_rating_judge import TEN, Runner
from test_p144j_auto_range import cache, rows, size

from yoyackbot.codex_engine import CodexSummaryEngine
from yoyackbot.domain import MessageRecord, SummaryResult
from yoyackbot.parser import OptionKind
from yoyackbot.scope import RangeScope, shortened_notice
from yoyackbot.state import ChannelStates, ChannelStatus

ALICE = 700000000000000001
BOB = 700000000000000002
CAROL = 700000000000000003
DAN = 700000000000000004


def member(guild, user_id, nick, global_name):
    return SimpleNamespace(
        id=user_id, guild=guild, nick=nick, global_name=global_name,
        display_name=nick or global_name, name="계정이름",
    )


def test_server_nicknames_reach_the_summary_candidates_and_mentions_only_for_this_request(
    tmp_path, monkeypatch,
):
    runner = Runner(
        ["### 🎲 대회 [[start:1]]\n__별빛 (1)__과 __별빛 (2)__이 날짜를 의논했소."],
        [candidates(*TEN[:2])], ["비슷함: 없음\n선택: 1"],
    )
    context = runtime(
        tmp_path, monkeypatch, max_bytes=500_000,
        engine=lambda settings: CodexSummaryEngine(settings, runner),
    )
    guild = context.channel.guild
    guild.query_members = AsyncMock(return_value=[
        member(guild, BOB, "별빛", "전역두번째"),
        member(guild, CAROL, None, "새표시명"),
        member(guild, ALICE, "별빛", "전역첫번째"),
    ])
    history = [
        MessageRecord(1, 1, 2, ALICE, "캐시첫번째", f"<@{BOB}> 대회 날짜는요?", NOW - timedelta(hours=9)),
        MessageRecord(2, 1, 2, BOB, "캐시두번째", f"<@!{ALICE}> 주말요", NOW - timedelta(hours=8)),
        MessageRecord(3, 1, 2, CAROL, "옛닉네임", "일요일 어때요?", NOW - timedelta(hours=7)),
        MessageRecord(4, 1, 2, DAN, "저장된이름", "좋아요", NOW - timedelta(hours=6)),
        MessageRecord(5, 1, 2, ALICE, "캐시변경됨", "저도요", NOW - timedelta(hours=5)),
    ]
    cache(context, history)
    notices = AsyncMock()
    asyncio.run(context.workflow.run(request(), context.channel, context.lease, notices))
    notices.assert_not_awaited()
    guild.query_members.assert_awaited_once()
    query = guild.query_members.await_args.kwargs
    assert sorted(query["user_ids"]) == [ALICE, BOB, CAROL, DAN]
    assert query["cache"] is False
    assert sorted(runner.kinds) == ["cands", "judge", "summary"]
    labels = {"P1": "별빛 (1)", "P2": "별빛 (2)", "P3": "새표시명", "P4": "저장된이름"}
    for kind, block, prompt in runner.calls:
        assert all(str(value) not in prompt for value in (ALICE, BOB, CAROL, DAN))
        assert not any(raw in prompt for raw in (
            "캐시첫번째", "캐시두번째", "옛닉네임", "캐시변경됨", "전역두번째", "전역첫번째", "계정이름",
        ))
        if kind == "judge":
            continue
        assert block[0]["speaker_names"] == labels
        messages = [item for item in block if item["type"] == "message"]
        assert [m["display_name"] for m in messages] == [*labels.values(), "별빛 (1)"]
        assert messages[0]["body"] == "@별빛 (2) 대회 날짜는요?"
        assert messages[1]["body"] == "@별빛 (1) 주말요"
    context.channel.send.assert_awaited_once()
    assert "https://discord.com/channels/1/2/1)" in context.channel.send.await_args.args[0]
    saved = context.workflow.collector.messages.recent(1, 2, NOW - timedelta(days=1), NOW)
    assert [r.author_name for r in saved] == [r.author_name for r in history]


@pytest.mark.parametrize("grows", [True, False])
def test_input_limit_uses_the_same_names_as_the_final_model_call(tmp_path, monkeypatch, grows):
    selected = rows([timedelta(hours=i) for i in (3, 2, 1)], length=200)
    short = [replace(r, author_name="봄") for r in selected]
    long = [replace(r, author_name="서버에서설정한긴별명") for r in selected]
    stored, current = (short, long) if grows else (long, short)
    req = replace(request(), request_note="평가 빼줘")
    limit = size(short, req.request_note)
    assert size(long[-2:], req.request_note) <= limit < size(long, req.request_note)
    runner = Runner(["### 토론 [[start:1]]\n의견을 모았소."])
    context = runtime(
        tmp_path, monkeypatch, max_bytes=limit,
        engine=lambda settings: CodexSummaryEngine(settings, runner),
    )
    cache(context, stored)
    guild = context.channel.guild
    guild.query_members = AsyncMock(return_value=[member(guild, 7, current[0].author_name, "전역")])
    notices = AsyncMock()
    asyncio.run(context.workflow.run(req, context.channel, context.lease, notices))
    if grows:
        notices.assert_awaited_once_with(shortened_notice(RangeScope(OptionKind.HOURS, 2), req.mode))
    else:
        notices.assert_not_awaited()
    expected = current[-2:] if grows else current
    assert runner.kinds == ["summary"]
    messages = runner.calls[0][1][1:]
    assert [(row["display_name"], row["body"]) for row in messages] == [
        (m.author_name, m.content) for m in expected
    ]
    context.channel.send.assert_awaited_once()
    assert f"/1/2/{expected[0].message_id})" in context.channel.send.await_args.args[0]


def test_same_cached_message_uses_new_nick_after_rename_and_cache_refresh(tmp_path, monkeypatch):
    async def scenario():
        context = runtime(tmp_path, monkeypatch, max_bytes=500_000)
        context.workflow.states = ChannelStates()  # Allow a second request without waiting.
        guild = context.channel.guild
        guild.query_members = AsyncMock(side_effect=[
            [member(guild, ALICE, name, "전역")] for name in ("첫별명", "새별명")
        ])
        row = MessageRecord(1, 1, 2, ALICE, "저장된이름", "영화 볼래요?", NOW - timedelta(hours=1))
        cache(context, [row])
        received = []

        async def generate(messages, **kwargs):
            received.append(messages[0].author_name)
            # A fresh observation of the same DB record must still pass the publish guard.
            context.workflow.collector.messages.upsert(
                row, cached_at=NOW + timedelta(seconds=len(received)),
            )
            return SummaryResult("영화 이야기를 했소.", "fake", 1)

        context.engine.summarize.side_effect = generate
        notices = AsyncMock()
        for _ in range(2):
            await context.workflow.run(request(), context.channel, context.lease, notices)
        assert received == ["첫별명", "새별명"]
        assert context.channel.send.await_count == 2
        notices.assert_not_awaited()

    asyncio.run(scenario())


@pytest.mark.parametrize("invalidate", ["delete", "unwatch"])
def test_cache_invalidated_during_member_lookup_stops_before_model(tmp_path, monkeypatch, invalidate):
    async def scenario():
        context = runtime(tmp_path, monkeypatch, max_bytes=500_000)
        cache(context, rows([timedelta(hours=1)]))
        guild = context.channel.guild
        collector = context.workflow.collector

        async def lookup(**kwargs):
            if invalidate == "delete":
                collector.messages.delete_many(1, 2, {1})
            else:
                collector.watches.replace(1, frozenset({9}))
            return [member(guild, 7, "현재별명", "전역")]

        guild.query_members = AsyncMock(side_effect=lookup)
        await context.workflow.run(request(), context.channel, context.lease, AsyncMock())
        guild.query_members.assert_awaited_once()
        context.engine.summarize.assert_not_awaited()
        context.channel.send.assert_not_awaited()
        assert await context.workflow.states.status(1, 2) is ChannelStatus.IDLE

    asyncio.run(scenario())
