"""Public speech-style reports use a single speaker and share the summary channel slot."""

import asyncio
import json
import logging
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_p3_input_budget import NOW, fill, runtime
from test_p144j_auto_range import cache, time_request

from yoyackbot.codex import CodexFailure
from yoyackbot.codex_runner import CodexRunError
from yoyackbot.cooldown import SQLiteCooldownStore
from yoyackbot.domain import MessageRecord
from yoyackbot.settings_backup import backup_settings
from yoyackbot.speech_style import StyleReport
from yoyackbot.state import AdmissionKind, ChannelStates, CooldownKind
from yoyackbot.tone_presets import BY_KEY
from yoyackbot.watch_store import SQLiteWatchStore

REPORT = StyleReport("🧬 별빛님의 말투 분석 결과", "말끝에 웃음이 달렸소.", 1)
ROW = MessageRecord(2000, 1, 2, 3, "옛별명", "합성 발화", NOW - timedelta(minutes=1))


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    context = runtime(tmp_path, monkeypatch, max_bytes=500_000)
    context.engine.analyze_style = AsyncMock(return_value=REPORT)
    context.channel.history = AsyncMock(side_effect=AssertionError("must only read the cache"))
    return context


async def analyze(ctx, notice, *, user=3):
    target = SimpleNamespace(id=user, guild=ctx.channel.guild, bot=False, display_name="별빛")
    return await ctx.workflow.run_style(
        ctx.channel, ctx.lease, notice, target=target, accepted_at=NOW,
    )


def test_last_2000_eligible_messages_only_with_server_nickname_and_tone(ctx, caplog):
    caplog.set_level(logging.INFO)
    # 2,002 interleaved messages by each of four speakers. The summary limit is 1,000.
    fill(ctx.path, 8_008, body="합성 대화")
    cache(ctx, [
        replace(ROW, message_id=8009, content="  \t!!요약좀 3시간"),
        replace(ROW, message_id=8010, content="  \n\t ", has_attachment=True),
        replace(ROW, message_id=8011, guild_id=22),
        replace(ROW, message_id=8012, channel_id=55),
        replace(ROW, message_id=8013, created_at=NOW),
        replace(ROW, message_id=8014, author_id=4),
        replace(ROW, message_id=8015, content="\u3000\u00a0\t\u2009"),
        replace(ROW, message_id=8016, content="\u00a0 \u3000!!요약좀"),
    ])
    tone = BY_KEY["marine"].tone
    ctx.workflow.tones.save(1, tone, expected_version=0)
    ctx.workflow.speeds.set(1, True)
    notice = AsyncMock()
    assert asyncio.run(analyze(ctx, notice)) == "success"
    notice.assert_not_awaited()
    ctx.channel.history.assert_not_called()
    ctx.engine.analyze_style.assert_awaited_once()
    args, kwargs = ctx.engine.analyze_style.await_args
    assert [m.message_id for m in args[0]] == list(range(9, 8009, 4))
    assert kwargs["tone"] == tone and kwargs["display_name"] == "별빛" and kwargs["fast"]
    ctx.channel.send.assert_awaited_once()
    post = ctx.channel.send.await_args
    assert post.args[0] == REPORT.text
    mentions = post.kwargs["allowed_mentions"]
    assert not mentions.users and not mentions.roles and not mentions.everyone
    assert all(text not in caplog.text for text in ("합성 대화", "합성 발화", "별빛"))


def test_empty_history_can_retry_with_even_one_retained_message_older_than_a_week(ctx):
    async def scenario():
        notice = AsyncMock()
        cache(ctx, [
            replace(ROW, author_id=4),
            replace(ROW, message_id=2001, content="\u3000"),
            replace(ROW, message_id=2002, content="\u2002!!명령어"),
        ])
        assert await analyze(ctx, notice) == "empty"
        notice.assert_awaited_once()
        ctx.engine.analyze_style.assert_not_awaited()
        ctx.channel.send.assert_not_awaited()
        cache(ctx, [replace(
            ROW, message_id=51, content="\u3000안녕", created_at=NOW - timedelta(days=12),
        )])
        assert await analyze(ctx, notice) == "success"
        assert [m.message_id for m in ctx.engine.analyze_style.await_args.args[0]] == [51]
        ctx.channel.send.assert_awaited_once()

    asyncio.run(scenario())


@pytest.mark.parametrize(("change", "position"), [
    ("pending", 2000),
    # The final row of each 500-message validation batch must still be protected.
    ("edited", 500), ("edited", 1000), ("edited", 1500), ("edited", 2000),
    ("deleted", 2000), ("unwatched", None), ("reconnect", None),
])
def test_analysis_checks_cache_before_model_and_again_before_post(ctx, change, position):
    async def scenario():
        fill(ctx.path, 8_000, body="합성 대화")
        messages = ctx.workflow.collector.messages
        message_id = (position - 1) * 4 + 1 if position else None
        if change == "pending":
            messages.update_content(1, 2, message_id, "확인 중", edited_at=None, cached_at=NOW)

        async def generate(selected, **_kwargs):
            assert len(selected) == 2_000
            if change == "edited":
                assert messages.update_content(1, 2, message_id, "수정", edited_at=NOW, cached_at=NOW)
            elif change == "deleted":
                assert messages.delete_many(1, 2, {message_id}) == 1
            elif change == "unwatched":
                ctx.workflow.collector.watches.replace(1, frozenset())
            elif change == "reconnect":
                messages.mark_all_watched_recheck(NOW - timedelta(hours=1), NOW, reason="gateway_gap")
            return REPORT

        ctx.engine.analyze_style.side_effect = generate
        notice = AsyncMock()
        assert await analyze(ctx, notice) in {"not_ready", "invalidated"}
        assert ctx.engine.analyze_style.await_count == (0 if change == "pending" else 1)
        notice.assert_awaited_once()
        ctx.channel.send.assert_not_awaited()
        assert await ctx.workflow.states.active(1, 2) is None
        assert SQLiteCooldownStore(ctx.path, table="style_cooldowns").remaining(1, 2, NOW) == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("running", ["summary", "style"])
def test_running_job_rejects_competing_requests_without_a_second_model_call(ctx, running):
    async def scenario():
        cache(ctx, [ROW])
        entered, release = asyncio.Event(), asyncio.Event()
        model = ctx.engine.summarize if running == "summary" else ctx.engine.analyze_style

        async def generate(*_args, **_kwargs):
            entered.set()
            await release.wait()
            return model.return_value

        async def summary(notice):
            await ctx.workflow.run(time_request(), ctx.channel, ctx.lease, notice)

        model.side_effect = generate
        first = asyncio.create_task(
            summary(AsyncMock()) if running == "summary" else analyze(ctx, AsyncMock())
        )
        try:
            await entered.wait()
            second = AsyncMock()
            assert await analyze(ctx, second, user=4) == "busy"
            second.assert_awaited_once()
            assert ("요약" if running == "summary" else "분석") in second.await_args.args[0]
            if running == "style":
                duplicate = AsyncMock()
                await summary(duplicate)
                duplicate.assert_awaited_once()
                assert "분석" in duplicate.await_args.args[0]
                assert await ctx.workflow.run_idiom(
                    1, ctx.channel, ctx.lease, AsyncMock(), accepted_at=NOW,
                    trigger_message_id=None,
                ) == "busy"
            ctx.channel.send.assert_not_awaited()
        finally:
            release.set()
            await first
        assert ctx.engine.summarize.await_count + ctx.engine.analyze_style.await_count == 1
        ctx.channel.send.assert_awaited_once()

    asyncio.run(asyncio.wait_for(scenario(), 5))


@pytest.mark.parametrize("failure", ["model", "post"])
def test_model_and_post_errors_release_the_slot_and_allow_immediate_retry(ctx, failure):
    async def scenario():
        cache(ctx, [ROW])
        if failure == "model":
            ctx.engine.analyze_style.side_effect = CodexRunError(CodexFailure.TIMEOUT)
        else:
            ctx.channel.send.side_effect = OSError("post failed")
        assert await analyze(ctx, AsyncMock()) == f"{failure}_error"
        assert await ctx.workflow.states.active(1, 2) is None
        ctx.engine.analyze_style.side_effect = ctx.channel.send.side_effect = None
        assert await analyze(ctx, AsyncMock()) == "success"

    asyncio.run(scenario())


def test_shutdown_cancels_the_inflight_analysis_and_releases_the_queue(ctx):
    async def scenario():
        cache(ctx, [ROW])
        entered = asyncio.Event()

        async def generate(*_args, **_kwargs):
            entered.set()
            await asyncio.Event().wait()

        ctx.engine.analyze_style.side_effect = generate
        task = asyncio.create_task(analyze(ctx, AsyncMock()))
        await entered.wait()
        assert await ctx.workflow.queue.snapshot() == (1, 0, False)
        await ctx.workflow.shutdown()
        assert task.cancelled()
        assert await ctx.workflow.queue.snapshot() == (0, 0, True)
        assert await ctx.workflow.states.active(1, 2) is None
        ctx.channel.send.assert_not_awaited()

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_style_cooldown_is_per_channel_persists_and_is_independent_of_summary(ctx):
    async def scenario():
        cache(ctx, [ROW])
        assert await analyze(ctx, AsyncMock()) == "success"
        notice = AsyncMock()
        assert await analyze(ctx, notice, user=4) == "cooldown"
        notice.assert_awaited_once()
        assert "초" in notice.await_args.args[0]
        assert (await ctx.workflow.states.admit(1, 2)).kind is AdmissionKind.ACCEPTED
        await ctx.workflow.states.finish_success(1, 2, NOW)
        ctx.engine.analyze_style.assert_awaited_once()

        summary = SQLiteCooldownStore(ctx.path, duration_seconds=120)
        summary.record_success(1, 2, NOW + timedelta(seconds=1))
        styles = SQLiteCooldownStore(ctx.path, duration_seconds=60, table="style_cooldowns")
        later = ChannelStates(
            summary, style_cooldowns=styles, clock=lambda: NOW + timedelta(seconds=45),
        )
        assert (await later.admit(1, 2, kind=CooldownKind.STYLE)).remaining_seconds == 15
        assert (await later.admit(1, 9, kind=CooldownKind.STYLE)).kind is AdmissionKind.ACCEPTED
        expired = ChannelStates(
            summary, style_cooldowns=styles, clock=lambda: NOW + timedelta(minutes=1),
        )
        assert (await expired.admit(1, 2)).kind is AdmissionKind.COOLDOWN
        assert (await expired.admit(1, 2, kind=CooldownKind.STYLE)).kind is AdmissionKind.ACCEPTED

    asyncio.run(scenario())


def test_style_cooldowns_stay_out_of_settings_backups_and_follow_channel_removal(tmp_path):
    path = tmp_path / "style.db"
    watches = SQLiteWatchStore(path)
    watches.replace(1, frozenset({2, 3, 4}))
    styles = SQLiteCooldownStore(path, duration_seconds=60, table="style_cooldowns")
    for channel in (2, 3, 4):
        styles.record_success(1, channel, NOW)
    backup = json.loads(backup_settings(path, tmp_path / "backups").read_text())
    assert "style_cooldowns" not in backup and backup["cooldowns"] == []
    watches.replace(1, frozenset({3, 4}))
    assert styles.remaining(1, 2, NOW) == 0
    watches.remove_channel(1, 3)
    assert styles.remaining(1, 3, NOW) == 0
    assert styles.remaining(1, 4, NOW) == 60
    watches.remove_guild(1)
    assert styles.remaining(1, 4, NOW) == 0
