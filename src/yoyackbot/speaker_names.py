"""Request-local, safe display labels for stable Discord speaker IDs."""

import asyncio
import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import replace
from itertools import batched

import discord
from aiohttp import ClientError

from yoyackbot.domain import MessageRecord

_UNSAFE = str.maketrans({
    "@": "＠", "<": "〈", ">": "〉", "`": "′", "*": "＊", "_": "＿",
    "~": "～", "|": "｜", "[": "［", "]": "］", "(": "（", ")": "）",
    "#": "＃", "\\": "＼",
})
_INTERNAL_LABEL = re.compile(r"P[1-9][0-9]*", re.IGNORECASE)
MAX_NAME_LENGTH = 32
MEMBER_BATCH_SIZE = 100
MEMBER_LOOKUP_SECONDS = 4.0


def safe_display_name(raw: str) -> str | None:
    """Return a one-line visible label, or None when no reliable name survives."""
    normalized = unicodedata.normalize("NFC", raw)
    printable = "".join(
        character for character in normalized
        if character.isprintable() or character.isspace()
    )
    name = " ".join(printable.split()).strip()
    if not name or name.casefold() == "unknown" or _INTERNAL_LABEL.fullmatch(name):
        return None
    return name.translate(_UNSAFE)[:MAX_NAME_LENGTH].strip() or None


def _member_name(member: discord.Member) -> str | None:
    for field in ("nick", "display_name", "global_name", "name"):
        value = getattr(member, field, None)
        if isinstance(value, str) and (name := safe_display_name(value)):
            return name
    return None


async def with_guild_names(
    guild: discord.Guild, messages: tuple[MessageRecord, ...],
) -> tuple[MessageRecord, ...]:
    """Use current guild names for this summary only. Keep stored names for missing members."""
    # The client deliberately doesn't cache the entire guild. Ask only for distinct
    # speakers in this bounded read, newest first, under one deadline for the request.
    authors = dict.fromkeys(
        row.author_id for row in reversed(messages) if row.guild_id == guild.id
    )
    names: dict[int, str] = {}
    cached = getattr(guild, "get_member", None)
    if cached is not None:
        for author in authors:
            member = cached(author)
            if (member is not None and member.id == author and member.guild.id == guild.id
                    and (name := _member_name(member))):
                names[author] = name
    query = getattr(guild, "query_members", None)
    if query is not None and len(names) < len(authors):
        missing = (author for author in authors if author not in names)
        try:
            async with asyncio.timeout(MEMBER_LOOKUP_SECONDS):
                for batch in batched(missing, MEMBER_BATCH_SIZE):
                    members = await query(user_ids=list(batch), limit=len(batch), cache=False)
                    for member in members:
                        if member.id not in batch or member.guild.id != guild.id:
                            continue
                        if name := _member_name(member):
                            names[member.id] = name
        except (discord.DiscordException, ClientError, OSError, RuntimeError):
            # A disconnect or timeout must not discard names from completed batches.
            pass
    if not names:
        return messages

    def renamed(row: MessageRecord) -> MessageRecord:
        name = names.get(row.author_id)
        if row.guild_id != guild.id or not name or row.author_name == name:
            return row
        return replace(row, author_name=name)

    return tuple(map(renamed, messages))


def speaker_labels(messages: Sequence[MessageRecord]) -> dict[int, str]:
    """Prefer each author's latest valid in-range name and number collisions by first turn."""
    ordered = sorted(messages, key=lambda item: (item.created_at, item.message_id))
    latest: dict[int, str] = {}
    authors = dict.fromkeys(item.author_id for item in ordered)
    for item in ordered:
        candidate = safe_display_name(item.author_name)
        if candidate is not None:
            latest[item.author_id] = candidate
    bases = {author_id: latest.get(author_id, "사용자") for author_id in authors}
    duplicate_counts = Counter(bases.values())
    ordinals: dict[str, int] = defaultdict(int)
    labels = {}
    for author_id, base in bases.items():
        if duplicate_counts[base] > 1:
            ordinals[base] += 1
            labels[author_id] = f"{base} ({ordinals[base]})"
        else:
            labels[author_id] = base
    return labels
