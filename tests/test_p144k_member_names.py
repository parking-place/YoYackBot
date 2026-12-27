"""Guild nickname lookup without a network connection or a member cache."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from yoyackbot import speaker_names
from yoyackbot.discord import required_intents
from yoyackbot.domain import MessageRecord
from yoyackbot.speaker_names import with_guild_names


def message(author, guild=1):
    return MessageRecord(author, guild, 2, author, "저장명", "안녕", datetime(2026, 1, 1, tzinfo=UTC))


def test_uncached_members_with_discord_gateway_chunk(monkeypatch):
    # Exercise discord.py's actual query, response routing and display name properties.
    async def scenario():
        async with discord.Client(
            intents=required_intents(), member_cache_flags=discord.MemberCacheFlags.none(),
        ) as client:
            state = client._connection
            guild = discord.Guild(data={"id": "1", "name": "합성", "roles": []}, state=state)
            state._guilds[guild.id] = guild

            async def request_chunks(guild_id, *, user_ids, limit, nonce, **kwargs):
                assert guild_id == 1 and limit == 3 and sorted(user_ids) == [10, 11, 12]
                members = [
                    {
                        "user": {
                            "id": str(uid), "username": "account", "discriminator": "0",
                            "avatar": None, "global_name": "표시명" if uid != 12 else None,
                        },
                        "nick": "서버별명" if uid == 10 else None,
                        "roles": [], "joined_at": None, "flags": 0,
                    }
                    for uid in user_ids
                ]
                asyncio.get_running_loop().call_soon(state.parse_guild_members_chunk, {
                    "guild_id": "1", "chunk_index": 0, "chunk_count": 1,
                    "nonce": nonce, "members": members,
                })

            socket = SimpleNamespace(request_chunks=request_chunks)
            monkeypatch.setattr(state, "_get_websocket", lambda *_: socket)
            async with asyncio.timeout(1):
                result = await with_guild_names(guild, tuple(map(message, (10, 11, 12))))
            assert [r.author_name for r in result] == ["서버별명", "표시명", "account"]
            assert not guild.members

    asyncio.run(scenario())


def test_only_distinct_speakers_from_this_guild_are_requested_newest_first():
    guild = SimpleNamespace(id=1)
    foreign = SimpleNamespace(id=2)
    history = (*map(message, range(1, 206)), message(1), message(1, 2), message(999, 2))

    async def query(*, user_ids, limit, cache):
        assert len(user_ids) == limit and cache is False
        return [
            *(SimpleNamespace(guild=guild, id=i, nick=f"별명{i}") for i in user_ids if i != 2),
            SimpleNamespace(guild=foreign, id=2, nick="타서버"),
            SimpleNamespace(guild=guild, id=999, nick="미요청"),
        ]

    guild.query_members = AsyncMock(side_effect=query)
    result = asyncio.run(with_guild_names(guild, history))
    batches = [c.kwargs["user_ids"] for c in guild.query_members.await_args_list]
    assert list(map(len, batches)) == [100, 100, 5]
    assert [i for batch in batches for i in batch] == [1, *range(205, 1, -1)]
    assert result[0].author_name == result[-3].author_name == "별명1"
    assert result[1] is history[1] and result[-2:] == history[-2:]
    assert all(r.author_name == "저장명" for r in history)


def test_local_member_and_name_safety():
    guild = SimpleNamespace(id=1, query_members=AsyncMock())
    guild.get_member = lambda uid: SimpleNamespace(
        guild=guild, id=uid, nick="@봄\n**" if uid == 1 else "P2", global_name="안전",
    )
    result = asyncio.run(with_guild_names(guild, (message(1), message(2))))
    assert [r.author_name for r in result] == ["＠봄 ＊＊", "안전"]
    guild.query_members.assert_not_awaited()


@pytest.mark.parametrize("failure", [discord.ClientException("offline"), TimeoutError()])
def test_a_failed_batch_keeps_known_names_and_falls_back_for_the_rest(failure):
    guild = SimpleNamespace(id=1)
    guild.query_members = AsyncMock(side_effect=[
        [SimpleNamespace(id=101, guild=guild, nick="확인됨")], failure,
    ])
    history = tuple(map(message, range(1, 102)))
    result = asyncio.run(with_guild_names(guild, history))
    assert result[-1].author_name == "확인됨" and result[:-1] == history[:-1]
    assert guild.query_members.await_count == 2


def test_lookup_deadline_does_not_swallow_external_cancellation(monkeypatch):
    async def blocked(**kwargs):
        await asyncio.Event().wait()

    guild = SimpleNamespace(id=1, query_members=blocked)
    history = (message(1),)
    monkeypatch.setattr(speaker_names, "MEMBER_LOOKUP_SECONDS", 0.01)
    assert asyncio.run(with_guild_names(guild, history)) == history
    guild.query_members = AsyncMock(side_effect=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(with_guild_names(guild, history))
