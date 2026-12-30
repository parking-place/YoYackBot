"""Exercise the registered /말투분석 command, its visibility, and channel boundaries."""

import asyncio
import json
import logging
from types import SimpleNamespace

import discord
import pytest
from test_p3_input_budget import fill
from test_p130_idiom import Runner, context
from test_p134_idiom_slash import interaction, posted, private
from test_p144l_style_model import VALID

from yoyackbot.notices import BOOK, CATALOG, localize
from yoyackbot.summary_format import utf16_length
from yoyackbot.tone_presets import PRESETS, preset_notices


def member(ctx, uid=7, *, bot=False):
    return SimpleNamespace(id=uid, guild=ctx.guild, bot=bot, display_name="현재별명")


@pytest.fixture(autouse=True)
def clear_notices():
    BOOK.load({})
    yield
    BOOK.load({})


def test_public_report_for_selected_member_private_cooldown(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    ctx = context(tmp_path, monkeypatch, 12, Runner([VALID]))
    cmd = ctx.client.tree.get_command("말투분석")
    assert cmd.guild_only and cmd.default_permissions is None
    assert "2000" in cmd.description.replace(",", "")
    option, = cmd.parameters
    assert option.type is discord.AppCommandOptionType.user and option.required
    assert option.name == "대상"
    first, second = interaction(ctx), interaction(ctx)

    async def scenario():
        try:
            await cmd.callback(first, member(ctx))
            await cmd.callback(second, member(ctx, 8))
        finally:
            await ctx.client.close()

    asyncio.run(scenario())
    first.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    first.delete_original_response.assert_awaited_once()
    assert private(first) == []
    assert private(second) == [CATALOG["style.cooldown"].text.format(seconds=60)]
    text, = posted(ctx)
    assert "현재별명님의 말투 분석" in text and "메시지 4개" in text
    assert "<@" not in text and "말투 능력치" in text and "창작 예문" in text
    mentions = ctx.channel.send.await_args.kwargs["allowed_mentions"]
    assert mentions.to_dict() == discord.AllowedMentions.none().to_dict()
    (_, rows), = ctx.runner.calls
    assert [r["body"] for r in rows] == ["대화 3", "대화 6", "대화 9", "대화 12"]
    assert "현재별명" not in caplog.text and "대화 3" not in caplog.text
    events = [json.loads(r.message) for r in caplog.records if '"style_request"' in r.message]
    assert [e["outcome"] for e in events] == ["success", "cooldown"]


@pytest.mark.parametrize(("available", "selected"), [
    (1, 1), (1999, 1999), (2000, 2000), (2001, 2000),
])
def test_style_sample_size_matches_model_report_and_metrics(
    tmp_path, monkeypatch, caplog, available, selected,
):
    caplog.set_level(logging.INFO)
    ctx = context(tmp_path, monkeypatch, 0, Runner([VALID]), max_messages="1000")
    # The target wrote every fourth message. The summary's own limit must not apply.
    fill(ctx.path, available * 4, body="합성 채팅")
    call = interaction(ctx)

    async def scenario():
        try:
            await ctx.client.tree.get_command("말투분석").callback(call, member(ctx, 3))
        finally:
            await ctx.client.close()

    asyncio.run(scenario())
    assert private(call) == []
    call.delete_original_response.assert_awaited_once()
    ctx.channel.history.assert_not_called()
    ctx.channel.fetch_message.assert_not_called()
    (_, rows), = ctx.runner.calls
    assert [r["body"] for r in rows] == ["합성 채팅"] * selected
    text, = posted(ctx)
    assert utf16_length(text) <= 2000
    assert f"메시지 {selected:,}개" in text
    assert ("표본 부족" in text) == (selected < 2000)
    event, = [json.loads(r.message) for r in caplog.records if '"style_request"' in r.message]
    assert event["outcome"] == "success" and event["messages"] == selected


@pytest.mark.parametrize("case", [
    "dm", "unwatched", "not_ready", "disconnected", "other_guild", "bot", "empty", "permissions",
])
def test_unavailable_or_invalid_target_never_runs_or_posts(tmp_path, monkeypatch, case):
    ctx = context(tmp_path, monkeypatch, 12, Runner([]), ready=case != "not_ready")
    target = member(ctx, 999 if case == "empty" else 7, bot=case == "bot")
    call = interaction(ctx, guild=case != "dm")
    if case == "other_guild":
        target.guild = SimpleNamespace(id=3)
    if case == "unwatched":
        ctx.client.watch_store.replace(1, frozenset({8}))
    if case == "disconnected":
        monkeypatch.setattr(ctx.client, "cache_available", lambda: False)
    if case == "permissions":
        monkeypatch.setattr("yoyackbot.workflow.valid_channel", lambda *_: False)

    async def scenario():
        try:
            await ctx.client.tree.get_command("말투분석").callback(call, target)
        finally:
            await ctx.client.close()

    asyncio.run(scenario())
    call.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    notice, = private(call)
    if case in {"bot", "other_guild"}:
        assert notice == CATALOG["style.target"].text
    elif case == "empty":
        assert notice == CATALOG["style.empty"].text
    assert ctx.runner.calls == [] and posted(ctx) == []
    ctx.channel.history.assert_not_called()
    ctx.channel.fetch_message.assert_not_called()


def test_busy_and_remaining_time_in_every_preset():
    for preset in PRESETS:
        entries = preset_notices(preset.key)
        BOOK.set(1, entries)
        assert localize(1, CATALOG["style.busy"].text) == entries["style.busy"]
        text = localize(1, CATALOG["style.cooldown"].text.format(seconds=37))
        assert text == entries["style.cooldown"].format(seconds=37) and "37" in text
