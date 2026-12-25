"""KST range headers and safe, ordered Discord message chunks."""

import re
from collections.abc import Sequence
from datetime import datetime
from zoneinfo import ZoneInfo

from yoyackbot.domain import MessageRecord, RangeRequest, RequestKind, SummaryResult
from yoyackbot.notices import localize
from yoyackbot.topic_links import clean_model_text, heading_indexes

_MENTION = re.compile(r"<@(?P<role>&)?!?(?P<user>\d+)>|<#(?P<channel>\d+)>")
_TOPIC_LINK = re.compile(r"\[[^\[\]\n]+\]\(https://discord\.com/channels/\d+/\d+/\d+\)$")


def utf16_length(text: str) -> int:
    """Count conservatively for Discord's UTF-16 based message limit."""
    return sum(2 if ord(character) > 0xFFFF else 1 for character in text)


def sanitize_mentions(text: str) -> str:
    def replace(match: re.Match[str]) -> str:
        if match.group("channel") is not None:
            return "#채널"
        return "@역할" if match.group("role") else "@사용자"

    clean = _MENTION.sub(replace, text)
    return clean.replace("@everyone", "＠everyone").replace("@here", "＠here")


def _clock(value: datetime) -> str:
    hour = value.hour
    return f"{'오전' if hour < 12 else '오후'} {hour % 12 or 12}시 {value.minute:02d}분"


def range_header(
    request: RangeRequest, messages: Sequence[MessageRecord], timezone: ZoneInfo,
    *, posted_at: datetime | None = None,
) -> str:
    """Describe the actual selected interval ending at the request acceptance time."""
    if request.kind is RequestKind.COUNT:
        if not messages:
            raise ValueError("Count summary needs selected messages")
        beginning = min(item.created_at for item in messages)
    else:
        assert request.start is not None
        beginning = request.start
    local_start = beginning.astimezone(timezone)
    local_end = request.accepted_at.astimezone(timezone)
    if (
        request.kind is RequestKind.TIME
        and local_start.date() == local_end.date()
        and local_start.hour == local_start.minute == 0
    ):
        label = "오늘 00시 00분"
    elif local_start.date() != local_end.date():
        year = f"{local_start.year}년 " if local_start.year != local_end.year else ""
        label = f"{year}{local_start.month}월 {local_start.day}일 {_clock(local_start)}"
    else:
        label = _clock(local_start)
    header = f"🗓️ {label}부터 지금까지의 요약이오."
    if posted_at is not None and (posted_at - request.accepted_at).total_seconds() >= 60:
        header += f" (⏰ 기준: {_clock(local_end)} KST)"
    return header


def _prefix_that_fits(text: str, budget: int) -> int:
    width = 0
    for index, character in enumerate(text):
        width += 2 if ord(character) > 0xFFFF else 1
        if width > budget:
            return index
    return len(text)


def _joins_previous(character: str) -> bool:
    """Emoji joiners, variation selectors, skin tones and tag characters belong to the left."""
    code = ord(character)
    return (code in (0x200D, 0x20E3) or 0xFE00 <= code <= 0xFE0F or 0x1F3FB <= code <= 0x1F3FF
            or 0xE0020 <= code <= 0xE007F)


def _cluster_safe(text: str, end: int) -> int:
    """Move a hard cut left so one emoji sequence is never split across two messages."""
    start = end
    while end > 1 and (_joins_previous(text[end]) or text[end - 1] == "\u200d"):
        end -= 1
    return end if end > 0 else start


def _topic_safe(text: str, end: int, budget: int) -> int:
    """Keep a linked heading together, or at least its link for an oversized title."""
    start = text.rfind("\n", 0, end) + 1
    if start == end or text[end] == "\n":
        return end
    # Only a heading or link that fits in one chunk needs protection.
    line = text[start:end + budget].partition("\n")[0]
    link = _TOPIC_LINK.search(line)
    if link is None:
        return end
    if not line.startswith("### ") or utf16_length(line) > budget:
        start += link.start()
        if start >= end or utf16_length(link.group()) > budget:
            return end
    # A soft break can fall inside a timestamp even when the entire line fits.
    return start if start else len(line)


def split_body(text: str, budget: int) -> tuple[str, ...]:
    """Keep every source character; prefer paragraph and line breaks before hard cuts."""
    if budget < 1:
        raise ValueError("Message budget must be positive")
    chunks: list[str] = []
    remaining = text
    while remaining:
        end = _prefix_that_fits(remaining, budget)
        if end == len(remaining):
            chunks.append(remaining)
            break
        if end < 1:
            raise ValueError("A character cannot fit in the message budget")
        lower = max(1, end // 2)
        for separator in ("\n\n", "\n", "다. ", ". ", " "):
            boundary = remaining.rfind(separator, lower, end)
            if boundary >= lower:
                end = boundary + len(separator)
                break
        else:
            end = _cluster_safe(remaining, end)
        end = _topic_safe(remaining, end, budget)
        chunks.append(remaining[:end])
        remaining = remaining[end:]
    return tuple(chunks)


def _link_topics(
    body: str, starts: tuple[int | None, ...], request: RangeRequest,
    messages: Sequence[MessageRecord], timezone: ZoneInfo, budget: int,
    guild_id: int, channel_id: int,
) -> str:
    """Turn validated source IDs into jump links only at the point of publication."""
    lines = body.splitlines()
    headings = list(heading_indexes(lines))
    if len(headings) != len(starts):
        return body
    selected = {
        row.message_id: row for row in messages
        if row.guild_id == guild_id and row.channel_id == channel_id
        and row.message_id != request.trigger_message_id and row.message_id > 0
    }
    if not selected:
        return body
    start = request.start or min(row.created_at for row in selected.values())
    first = start.astimezone(timezone).date()
    last = request.accepted_at.astimezone(timezone).date()
    pattern = "%H:%M" if first == last else "%m/%d %H:%M"
    if first.year != last.year:
        pattern = "%Y/%m/%d %H:%M"
    for index, source in zip(headings, starts, strict=True):
        if source is None or source not in selected:
            continue
        row = selected[source]
        label = row.created_at.astimezone(timezone).strftime(pattern)
        link = f"[{label}](https://discord.com/channels/{guild_id}/{channel_id}/{row.message_id})"
        if utf16_length(link) <= budget:
            lines[index] += " " + link
    return "\n".join(lines)


def format_summary(
    request: RangeRequest, messages: Sequence[MessageRecord], result: SummaryResult,
    timezone: ZoneInfo, *, limit: int = 1900, posted_at: datetime | None = None,
    guild_id: int | None = None, channel_id: int | None = None,
) -> tuple[str, ...]:
    """Place the range header (in the server's notice wording, 1.4.0) once and balance split
    fenced Markdown blocks."""
    # Removing emoji during composition can join fragments into a new URL.
    body = clean_model_text(sanitize_mentions(result.text)).strip()
    if not body:
        raise ValueError("Summary body must not be empty")
    header = localize(guild_id, range_header(request, messages, timezone, posted_at=posted_at))
    budget = limit - utf16_length(header) - 2 - 20
    if budget < 1:
        raise ValueError("Message limit leaves no room for summary")
    if result.topic_starts and guild_id is not None and channel_id is not None:
        body = _link_topics(
            body, result.topic_starts, request, messages, timezone, budget, guild_id, channel_id,
        )
    parts = split_body(body, budget)
    rendered: list[str] = []
    fenced = False
    for index, part in enumerate(parts, start=1):
        label = f"({index}/{len(parts)})\n" if len(parts) > 1 else ""
        prefix = f"{header}\n\n" if index == 1 else ""
        reopen = "```\n" if fenced else ""
        fenced = fenced ^ (part.count("```") % 2 == 1)
        close = "\n```" if fenced and index < len(parts) else ""
        chunk = prefix + label + reopen + part + close
        if utf16_length(chunk) > limit:
            raise ValueError("Formatted summary exceeds Discord message limit")
        rendered.append(chunk)
    return tuple(rendered)
