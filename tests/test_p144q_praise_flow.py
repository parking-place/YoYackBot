"""Public !!억빠 delivery through the text command, without contacting Discord or Terra."""

import asyncio
import json
import logging
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import call

import discord
import pytest
from test_p130_idiom import NOW, Runner, context, event, mid, run

from yoyackbot.backfill import _record as backfill_record
from yoyackbot.codex import CodexFailure
from yoyackbot.codex_runner import CodexRunError
from yoyackbot.job_queue import SummaryJobQueue
from yoyackbot.notices import CATALOG
from yoyackbot.parser import RouteKind, route_trigger
from yoyackbot.state import ChannelStatus
from yoyackbot.tone import SQLiteToneStore
from yoyackbot.tone_presets import BY_KEY
from yoyackbot.watch_gate import UNWATCHED_NOTICE

ANSWER = "이 한마디에 메뉴판 삼십 쪽이 조용히 덮였소.\n밥 한 끼로 회의 한 시간을 돌려주다니, 이게 복지요!"
MISSING = SimpleNamespace(status=404, reason="Not Found")


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    ctx = context(tmp_path, monkeypatch, 5, Runner([ANSWER]))
    ctx.command = event(ctx, "!!억빠", reply=True)
    # Cached row mid(1) says "대화 1". Only the current Discord message may be praised.
    ctx.original = SimpleNamespace(
        id=mid(1), guild=ctx.guild, channel=ctx.channel, content="점심은 국밥",
        edited_at=None, type=discord.MessageType.default,
    )
    ctx.channel.fetch_message.return_value = ctx.original
    return ctx


def test_only_the_live_original_reaches_the_model_and_receives_a_single_reply(ctx, caplog):
    caplog.set_level(logging.INFO)
    assert run(ctx, ctx.command) == [ANSWER]
    (prompt, rows), = ctx.runner.calls
    assert rows == [{"body": ctx.original.content}]
    assert "대화 1" not in prompt and str(ctx.original.id) not in prompt
    assert ctx.original.content not in caplog.text and ANSWER.splitlines()[0] not in caplog.text
    timeline, = [json.loads(r.message) for r in caplog.records if '"request_timing"' in r.message]
    assert timeline["kind"] == "praise" and timeline["outcome"] == "success"
    assert [(c["call"], c["effort"]) for c in timeline["codex"]] == [("praise", "medium")]
    ctx.channel.history.assert_not_called()
    assert ctx.channel.fetch_message.await_args_list == [call(mid(1)), call(mid(1))]
    kwargs = ctx.channel.send.await_args.kwargs
    ref = kwargs["reference"]
    assert isinstance(ref, discord.MessageReference)
    assert (ref.guild_id, ref.channel_id, ref.message_id) == (1, 2, ctx.original.id)
    assert ref.fail_if_not_exists is True
    assert kwargs["mention_author"] is False and kwargs["suppress_embeds"] is True
    assert kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()


@pytest.mark.parametrize("case", [
    "not_reply", "extra", "guild", "channel", "no_id", "invalid_id", "forward",
])
def test_invalid_request_never_fetches_or_generates(ctx, case):
    command = ctx.command
    if case == "not_reply":
        command = event(ctx, "!!억빠")
    elif case == "extra":
        command.content += " 열 줄로"
    elif case == "guild":
        command.reference.guild_id = 42
    elif case == "channel":
        command.reference.channel_id = 42
    elif case == "forward":
        command.reference.type = discord.MessageReferenceType.forward
    else:
        command.reference.message_id = None if case == "no_id" else "1234"
    assert run(ctx, command) == [CATALOG["praise.usage"].text]
    ctx.channel.fetch_message.assert_not_awaited()
    assert not ctx.runner.calls


@pytest.mark.parametrize("case", ["empty", "deleted", "forbidden"])
def test_unreadable_original_never_reaches_the_model(ctx, case):
    if case == "empty":
        ctx.original.content = " \t\n "
    elif case == "deleted":
        ctx.channel.fetch_message.side_effect = discord.NotFound(MISSING, "deleted")
    else:
        response = SimpleNamespace(status=403, reason="Forbidden")
        ctx.channel.fetch_message.side_effect = discord.Forbidden(response, "denied")
    key = "praise.empty" if case == "empty" else "praise.unavailable"
    assert run(ctx, ctx.command) == [CATALOG[key].text]
    assert not ctx.runner.calls


@pytest.mark.parametrize("change", ["deleted", "edited", "edited_back", "permission"])
def test_result_is_discarded_when_original_or_access_changes(ctx, monkeypatch, change):
    if change == "permission":
        monkeypatch.setattr("yoyackbot.workflow.valid_channel", lambda *_: not ctx.runner.calls)
    else:
        after = discord.NotFound(MISSING, "deleted")
        if change != "deleted":
            after = SimpleNamespace(**vars(ctx.original))
            after.edited_at = NOW
            if change == "edited":
                after.content = "점심은 냉면"
        ctx.channel.fetch_message.side_effect = [ctx.original, after]
    assert run(ctx, ctx.command) == [CATALOG["praise.unavailable"].text]
    assert len(ctx.runner.calls) == 1


@pytest.mark.parametrize("answers", [
    [CodexRunError(CodexFailure.TIMEOUT)],
    ["너무 긴 칭찬이오.\n" * 6, "@everyone"],
])
def test_model_failure_only_publishes_an_explanation(ctx, answers):
    ctx.runner.answers = list(answers)
    assert run(ctx, ctx.command) == [CATALOG["praise.failed"].text]
    assert len(ctx.runner.calls) == len(answers)


def test_deletion_at_send_never_reposts_praise_as_an_unthreaded_message(ctx):
    ctx.channel.send.side_effect = [discord.NotFound(MISSING, "deleted"), None]
    attempts = run(ctx, ctx.command)
    assert attempts[0] == ANSWER and attempts.count(ANSWER) == 1
    assert ctx.channel.send.await_args_list[0].kwargs["reference"].fail_if_not_exists is True


def test_command_is_not_conversation_even_after_edit_or_backfill(ctx):
    assert route_trigger("오늘 !!억빠 해 봄").kind is RouteKind.NONE
    ctx.command.content = "\u3000!!억빠\n"
    assert backfill_record(ctx.command, 1, 2) is None
    store = ctx.client.message_store
    assert store.update_content(
        1, 2, mid(5), ctx.command.content, edited_at=NOW - timedelta(seconds=1), cached_at=NOW,
    )
    window = 1, 2, NOW - timedelta(days=1), NOW
    assert store.latest(*window, 1)[0].message_id == mid(4)
    assert len(store.recent(*window)) == 4
    assert run(ctx, ctx.command) == [ANSWER]


@pytest.mark.parametrize("case", ["unwatched", "webhook", "bot", "dm", "thread"])
def test_no_praise_outside_eligible_requests(ctx, case):
    if case == "unwatched":
        ctx.client.watch_store.replace(1, frozenset())
    elif case == "webhook":
        ctx.command.webhook_id = 123
    elif case == "bot":
        ctx.command.author.bot = True
    elif case == "dm":
        ctx.command.guild = None
    else:
        ctx.channel.type = discord.ChannelType.public_thread
    assert run(ctx, ctx.command) == ([UNWATCHED_NOTICE] if case == "unwatched" else [])
    ctx.channel.fetch_message.assert_not_awaited()
    assert not ctx.runner.calls


def test_busy_during_praise_then_release_without_spending_summary_cooldown(ctx):
    async def scenario():
        workflow = ctx.client._get_workflow()
        entered, release = asyncio.Event(), asyncio.Event()
        execute = ctx.runner.execute

        async def delayed(*args):
            entered.set()
            await release.wait()
            return await execute(*args)

        ctx.runner.execute = delayed
        request = asyncio.create_task(ctx.client.on_message(ctx.command))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            assert await workflow.queue.snapshot() == (1, 0, False)
            await ctx.client.on_message(ctx.command)
            await ctx.client.on_message(event(ctx, "!!요약좀"))
            sent = [c.args[0] for c in ctx.channel.send.await_args_list]
            assert sent == [CATALOG["praise.busy"].text] * 2
            ctx.channel.fetch_message.assert_awaited_once()
        finally:
            release.set()
            await request
            await ctx.client.close()
        assert await workflow.states.status(1, 2) is ChannelStatus.IDLE

    asyncio.run(scenario())
    assert len(ctx.runner.calls) == 1 and ctx.channel.send.await_args.args[0] == ANSWER


def test_queue_full_releases_channel_for_retry_with_server_tone(ctx):
    voice = BY_KEY["marine"].tone
    SQLiteToneStore(ctx.path).save(1, voice, expected_version=0)

    async def scenario():
        workflow = ctx.client._get_workflow()
        workflow.queue = SummaryJobQueue(capacity=0)
        try:
            async with await workflow.queue.acquire():
                await ctx.client.on_message(ctx.command)
                assert ctx.channel.send.await_args.args[0] == CATALOG["praise.failed"].text
                assert not ctx.runner.calls and await workflow.states.active(1, 2) is None
            await ctx.client.on_message(ctx.command)
        finally:
            await ctx.client.close()

    asyncio.run(scenario())
    assert "해병님" in ctx.runner.calls[0][0] and ctx.channel.send.await_args.args[0] == ANSWER


@pytest.mark.parametrize("deleted", [False, True])
def test_no_stale_model_input_when_the_message_changes_in_the_queue(ctx, deleted):
    async def scenario():
        workflow = ctx.client._get_workflow()
        workflow.queue = SummaryJobQueue()
        ctx.command.created_at = NOW - timedelta(seconds=1)
        try:
            async with await workflow.queue.acquire():
                request = asyncio.create_task(ctx.client.on_message(ctx.command))
                async with asyncio.timeout(5):
                    while (await workflow.queue.snapshot())[1] != 1:
                        await asyncio.sleep(0.01)
                ctx.channel.fetch_message.assert_not_awaited()
                if deleted:
                    ctx.channel.fetch_message.side_effect = discord.NotFound(MISSING, "deleted")
                else:
                    ctx.original.edited_at = NOW
            await request
            assert not ctx.runner.calls
            assert ctx.channel.send.await_args.args[0] == CATALOG["praise.unavailable"].text
            assert await workflow.states.active(1, 2) is None
        finally:
            await ctx.client.close()

    asyncio.run(scenario())
