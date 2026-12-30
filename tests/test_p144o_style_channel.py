"""Server-only result routing through the registered commands, with no Discord traffic."""

import asyncio
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from aiohttp import ClientError
from test_channel_config import interaction as manage
from test_p3_input_budget import fill
from test_p130_idiom import NOW, Runner, context
from test_p134_idiom_slash import interaction, posted, private
from test_p144l_style_model import REPORT, VALID
from test_p144l_style_slash import member

from yoyackbot.channel_config import GUILD_ONLY, NOT_ALLOWED
from yoyackbot.cooldown import SQLiteCooldownStore
from yoyackbot.notices import BOOK, CATALOG, localize
from yoyackbot.style_channel import SQLiteStyleChannelStore
from yoyackbot.tone_presets import PRESETS, preset_notices

JUMP = "https://discord.com/channels/1/91/123456789123456789"


def notice(key):
    return CATALOG["style_channel." + key].text


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    BOOK.load({})
    ctx = context(tmp_path, monkeypatch, 6, Runner([VALID, VALID]))
    dest = Mock(spec=discord.TextChannel)
    dest.guild, dest.type, dest.id = ctx.guild, discord.ChannelType.text, 91
    dest.send = AsyncMock(return_value=SimpleNamespace(jump_url=JUMP))
    ctx.bot = discord.Permissions(view_channel=True, send_messages=True, read_message_history=True)
    ctx.reader = discord.Permissions(view_channel=True, read_message_history=True)
    dest.permissions_for.side_effect = lambda m: ctx.bot if m is ctx.guild.me else ctx.reader
    ctx.dest = dest
    ctx.guild.get_channel = {2: ctx.channel, 91: dest}.get
    ctx.configure = ctx.client.tree.get_command("말투분석채널")
    ctx.store = ctx.client.style_channels
    ctx.cooldown = SQLiteCooldownStore(ctx.path, duration_seconds=60, table="style_cooldowns")
    yield ctx
    BOOK.load({})
    asyncio.run(ctx.client.close())


async def settings(ctx, *, 채널=None, 초기화=False, **who):
    request = manage(guild=ctx.guild, **who)
    request.user.guild = ctx.guild
    await ctx.configure.callback(request, 채널=채널, 초기화=초기화)
    request.response.defer.assert_awaited_once_with(ephemeral=True)
    return request


async def analyze(ctx, *, uid=7):
    request = interaction(ctx)
    request.user.guild = ctx.guild
    if not hasattr(ctx.guild, "fetch_member"):
        ctx.guild.fetch_member = AsyncMock(return_value=request.user)
    await ctx.client.tree.get_command("말투분석").callback(request, member(ctx, uid))
    return request


@pytest.mark.parametrize("permission", [{"admin": True}, {"manage": True}, {"roles": (44,)}])
def test_private_configuration_status_conflict_and_reset(ctx, permission):
    ctx.client.manager_roles.replace(1, frozenset({44}))
    assert ctx.configure.guild_only
    assert [(p.name, p.type, p.required) for p in ctx.configure.parameters] == [
        ("채널", discord.AppCommandOptionType.channel, False),
        ("초기화", discord.AppCommandOptionType.boolean, False),
    ]

    async def scenario():
        assert private(await settings(ctx, **permission)) == [notice("default")]
        saved = await settings(ctx, 채널=ctx.dest, **permission)
        assert private(saved) == [notice("routed").format(channel="<#91>")]
        assert private(await settings(ctx, **permission)) == private(saved)
        assert private(await settings(ctx, 채널=ctx.dest, 초기화=True, **permission)) == [notice("conflict")]
        assert SQLiteStyleChannelStore(ctx.path).get(1) == 91 and ctx.store.get(2) is None
        assert ctx.client.watch_store.get(1) == {2}
        assert private(await settings(ctx, 초기화=True, **permission)) == [notice("reset")]
        assert ctx.store.get(1) is None
        ctx.dest.send.assert_not_awaited()
        ctx.channel.send.assert_not_awaited()

    asyncio.run(scenario())


def test_dm_and_ordinary_members_cannot_change_the_route(ctx):
    ctx.store.set(1, 91)
    denied = asyncio.run(settings(ctx, 초기화=True))
    denied.followup.send.assert_awaited_once_with(NOT_ALLOWED, ephemeral=True)
    dm = manage(guild=None, admin=True)
    asyncio.run(ctx.configure.callback(dm, 초기화=True))
    dm.response.send_message.assert_awaited_once_with(GUILD_ONLY, ephemeral=True)
    assert ctx.store.get(1) == 91


@pytest.mark.parametrize("bad", ["guild", "type", "missing", "bot_send", "bot_read", "user_view", "user_read"])
def test_unusable_destination_never_saves_or_triggers_analysis(ctx, bad):
    if bad == "guild":
        ctx.dest.guild = SimpleNamespace(id=3)
    elif bad == "type":
        ctx.dest.type = discord.ChannelType.news
    elif bad == "missing":
        ctx.guild.get_channel = lambda _: None
    elif bad == "bot_send":
        ctx.bot.send_messages = False
    elif bad == "bot_read":
        ctx.bot.read_message_history = False
    elif bad == "user_view":
        ctx.reader.view_channel = False
    else:
        ctx.reader.read_message_history = False
    assert private(asyncio.run(settings(ctx, 채널=ctx.dest, admin=True))) == [notice("unavailable")]
    assert ctx.store.get(1) is None
    ctx.store.set(1, 91)
    assert private(asyncio.run(analyze(ctx))) == [notice("unavailable")]
    assert ctx.runner.calls == [] and posted(ctx) == []
    ctx.dest.send.assert_not_awaited()


@pytest.mark.parametrize("destination", [None, 2, 91])
def test_targeted_preview_only_when_routed_and_cooldown_stays_here(ctx, destination):
    ctx.store.set(1, destination)
    request = asyncio.run(analyze(ctx))
    assert not private(request)
    request.delete_original_response.assert_awaited_once()
    (_, rows), = ctx.runner.calls
    assert [m["body"] for m in rows] == ["대화 3", "대화 6"]
    ctx.channel.send.assert_awaited_once()
    mentions = ctx.channel.send.await_args.kwargs["allowed_mentions"]
    if destination == 91:
        ctx.dest.send.assert_awaited_once()
        report = ctx.dest.send.await_args.args[0]
        assert "현재별명님의 말투 분석" in report and "<@" not in report
        assert REPORT["quip"] in report
        preview, = posted(ctx)
        assert preview == (
            "🧬 **<@7>님의 말투를 해부했소!**\n📊 메시지 2개 분석 완료 · 표본 부족\n\n"
            f"> {REPORT['quip']}\n\n🔗 **[전체 분석 결과 보기]({JUMP})**"
        )
        assert ctx.channel.send.await_args.kwargs["suppress_embeds"] is True
        assert [user.id for user in mentions.users] == [7]
        assert not mentions.roles and not mentions.everyone and not mentions.replied_user
        assert ctx.dest.send.await_args.kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
        ctx.guild.fetch_member.assert_awaited_once_with(request.user.id)
    else:
        assert "현재별명님의 말투 분석" in posted(ctx)[0] and "discord.com" not in posted(ctx)[0]
        assert mentions.to_dict() == discord.AllowedMentions.none().to_dict()
        ctx.guild.fetch_member.assert_not_awaited()
        ctx.dest.send.assert_not_awaited()
    assert ctx.cooldown.remaining(1, 2, NOW) == 60 and ctx.cooldown.remaining(1, 91, NOW) == 0
    assert private(asyncio.run(analyze(ctx))) == [CATALOG["style.cooldown"].text.format(seconds=60)]
    ctx.channel.send.assert_awaited_once()


@pytest.mark.parametrize(("available", "selected"), [(1999, 1999), (2001, 2000)])
def test_preview_uses_actual_sample_and_selected_member(ctx, available, selected):
    ctx.store.set(1, 91)
    fill(ctx.path, available * 4, body="합성 대화")  # Every fourth row belongs to member 3.
    assert not private(asyncio.run(analyze(ctx, uid=3)))
    (_, rows), = ctx.runner.calls
    assert len(rows) == selected
    preview, = posted(ctx)
    assert "<@3>" in preview and preview.count("<@") == 1
    assert [u.id for u in ctx.channel.send.await_args.kwargs["allowed_mentions"].users] == [3]
    for text in (preview, ctx.dest.send.await_args.args[0]):
        assert f"메시지 {selected:,}개" in text
        assert ("표본 부족" in text) == (selected < 2000)


def test_marine_preview_uses_only_the_corrected_escaped_quip(ctx):
    ctx.store.set(1, 91)
    BOOK.set(1, preset_notices("marine"))
    ctx.runner.answers = [
        json.dumps({**REPORT, "quip": "<@9> @everyone"}),
        json.dumps({**REPORT, "quip": "마침표 대신 **웃음**을 찍습니다!"}),
    ]
    assert not private(asyncio.run(analyze(ctx)))
    assert len(ctx.runner.calls) == 2
    preview, = posted(ctx)
    assert "해병님" in preview and preview.count(JUMP) == 1
    assert "<@7>" in preview and preview.count("@") == 1
    ctx.dest.send.assert_awaited_once()
    for text in (preview, ctx.dest.send.await_args.args[0]):
        assert r"> 마침표 대신 \*\*웃음\*\*을 찍습니다!" in text


def test_error_sending_report_is_private_and_retriable(ctx):
    ctx.store.set(1, 91)
    ctx.dest.send.side_effect = OSError("synthetic")
    assert private(asyncio.run(analyze(ctx))) == [CATALOG["style.failed"].text]
    assert posted(ctx) == [] and ctx.cooldown.remaining(1, 2, NOW) == 0
    ctx.dest.send.side_effect = None
    assert private(asyncio.run(analyze(ctx))) == [] and JUMP in posted(ctx)[0]


@pytest.mark.parametrize("failure", [OSError, ClientError, discord.DiscordException])
def test_error_sending_link_keeps_private_link_report_and_cooldown(ctx, failure):
    ctx.store.set(1, 91)
    ctx.channel.send.side_effect = failure("synthetic")
    request = asyncio.run(analyze(ctx))
    assert private(request) == [notice("link_failed") + "\n<" + JUMP + ">"]
    mentions = request.edit_original_response.await_args.kwargs["allowed_mentions"]
    assert mentions.to_dict() == discord.AllowedMentions.none().to_dict()
    request.delete_original_response.assert_not_awaited()
    ctx.dest.send.assert_awaited_once()
    assert ctx.cooldown.remaining(1, 2, NOW) == 60


@pytest.mark.parametrize("change", ["reset", "set", "delete", "bot", "caller", "leave"])
def test_destination_and_reader_are_rechecked_after_model(ctx, change):
    if change != "set":
        ctx.store.set(1, 91)
    old_execute = ctx.runner.execute

    async def execute(*args):
        output = await old_execute(*args)
        if change == "reset":
            ctx.store.set(1, None)
        elif change == "set":
            ctx.store.set(1, 91)
        elif change == "delete":
            await ctx.client.on_guild_channel_delete(ctx.dest)
        elif change == "bot":
            ctx.bot.send_messages = False
        elif change == "caller":
            ctx.dest.permissions_for.side_effect = lambda m: (
                ctx.bot if m is ctx.guild.me else discord.Permissions.none()
            )
        elif change == "leave":
            ctx.guild.fetch_member.side_effect = OSError()
        return output

    ctx.runner.execute = execute
    request = asyncio.run(analyze(ctx))
    assert private(request) == [notice("changed" if change in {"reset", "set", "delete"} else "unavailable")]
    assert not posted(ctx) and ctx.cooldown.remaining(1, 2, NOW) == 0
    ctx.dest.send.assert_not_awaited()
    if change == "delete":
        assert ctx.store.get(1) is None


def test_unreadable_setting_cannot_disclose_a_report_in_the_calling_channel(ctx, monkeypatch):
    monkeypatch.setattr(SQLiteStyleChannelStore, "get", Mock(side_effect=sqlite3.OperationalError()))
    assert private(asyncio.run(settings(ctx, admin=True))) == [notice("failed")]
    assert private(asyncio.run(analyze(ctx))) == [notice("failed")]
    assert not posted(ctx) and not ctx.runner.calls
    ctx.dest.send.assert_not_awaited()


def test_server_presets_keep_the_actual_destination_and_link(ctx):
    for preset in PRESETS:
        table = preset_notices(preset.key)
        BOOK.set(1, table)
        text = notice("routed").format(channel="<#91>")
        assert localize(1, text) == table["style_channel.routed"].format(channel="<#91>")
        title = notice("preview").format(target="<@7>")
        assert localize(1, title) == table["style_channel.preview"].format(target="<@7>")
        assert localize(1, title).count("<@7>") == 1
        assert localize(1, notice("link_failed") + "\n<" + JUMP + ">").endswith("<" + JUMP + ">")


def test_live_channel_deletion_resets_the_next_request_to_the_source(ctx):
    async def scenario():
        await settings(ctx, 채널=ctx.dest, admin=True)
        await ctx.client.on_guild_channel_delete(ctx.dest)
        request = await analyze(ctx)
        assert not private(request) and ctx.store.get(1) is None
        ctx.channel.send.assert_awaited_once()
        ctx.dest.send.assert_not_awaited()
        assert "말투 분석" in posted(ctx)[0] and JUMP not in posted(ctx)[0]

    asyncio.run(scenario())
