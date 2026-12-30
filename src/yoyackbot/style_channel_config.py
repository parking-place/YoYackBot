"""Server-scoped publication settings for /말투분석. The source watch never changes."""

import asyncio
import logging
import sqlite3

import discord
from discord import app_commands

from yoyackbot.channel_config import bot_command, valid_channel
from yoyackbot.manager_roles import ManagerRoleStore
from yoyackbot.notices import CATALOG, localize
from yoyackbot.style_channel import SQLiteStyleChannelStore

LOGGER = logging.getLogger(__name__)


def result_channel(
    guild: discord.Guild, channel_id: int, reader: discord.Member | discord.User | None,
) -> discord.TextChannel | None:
    """Resolve from current guild state. A link is useful only if its caller can follow it."""
    channel = guild.get_channel(channel_id)
    if (
        not isinstance(channel, discord.TextChannel) or channel.id != channel_id
        or channel.type is not discord.ChannelType.text or channel.guild.id != guild.id
        or not valid_channel(guild, channel_id)
        or getattr(getattr(reader, "guild", None), "id", None) != guild.id
    ):
        return None
    permissions = channel.permissions_for(reader)
    if not permissions.view_channel or not permissions.read_message_history:
        return None
    return channel


def install_style_channel_command(
    tree: app_commands.CommandTree, store: SQLiteStyleChannelStore, roles: ManagerRoleStore,
) -> None:
    @tree.command(name="말투분석채널", description="말투 분석 결과 채널을 지정하거나 현재 설정을 확인하오")
    @app_commands.describe(
        채널="전체 결과를 공개할 텍스트 채널. 다른 채널에서 요청하면 그곳에 대상자 멘션과 한줄평, 링크를 남기오",
        초기화="참을 선택하면 명령을 쓴 채널에 결과만 올리는 기본값으로 돌아가오",
    )
    @bot_command(roles)
    async def configure(
        interaction: discord.Interaction, 채널: discord.TextChannel | None = None,
        초기화: bool = False,
    ) -> None:
        guild = interaction.guild
        assert guild is not None  # bot_command already acknowledged the request privately

        async def reply(key: str, **values: str) -> None:
            text = CATALOG[f"style_channel.{key}"].text.format(**values)
            await interaction.edit_original_response(
                content=localize(guild.id, text), allowed_mentions=discord.AllowedMentions.none(),
            )

        if 초기화 and 채널 is not None:
            await reply("conflict")
            return
        try:
            if 초기화:
                await asyncio.to_thread(store.set, guild.id, None)
                await reply("reset")
                return
            if 채널 is not None:
                if 채널.guild.id != guild.id or result_channel(guild, 채널.id, interaction.user) is None:
                    await reply("unavailable")
                    return
                channel_id = 채널.id
                await asyncio.to_thread(store.set, guild.id, channel_id)
            else:
                channel_id = await asyncio.to_thread(store.get, guild.id)
                if channel_id is None:
                    await reply("default")
                    return
                if result_channel(guild, channel_id, interaction.user) is None:
                    await reply("unavailable")
                    return
        except sqlite3.Error:
            LOGGER.warning("style_channel_settings_failed")
            await reply("failed")
            return
        await reply("routed", channel=f"<#{channel_id}>")
