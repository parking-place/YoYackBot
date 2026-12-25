"""Decode topic references without treating model output as a Discord destination."""

import re
from collections.abc import Iterator, Sequence

from yoyackbot.domain import MessageRecord
from yoyackbot.output_quality import is_group_heading

_START = re.compile(r" \[\[start:([1-9][0-9]{0,8})\]\]$")
_MARKER = re.compile(r"\[\[\s*start\b[^\]\r\n]*\]{0,2}", re.IGNORECASE)
_MASKED_LINK = re.compile(r"\[([^\[\]\r\n]*)\]\(\s*<?https?://[^\s)]*\)", re.IGNORECASE)
_URL = re.compile(r"<?(?:https?://|\bdiscord(?:app)?\.com/channels/)[^\s<>]+>?", re.IGNORECASE)


def clean_model_text(text: str) -> str:
    """Never forward a supplied link or a misplaced reference to Discord or the rating judge."""
    text = _MARKER.sub("", text)
    return _URL.sub("", _MASKED_LINK.sub(r"\1", text))


def heading_indexes(lines: Sequence[str]) -> Iterator[int]:
    """Count only real headings. A quoted or fenced example is not a new topic."""
    fenced = False
    for index, line in enumerate(lines):
        if line.lstrip().startswith("```"):
            fenced = not fenced
        elif not fenced and line.startswith("### "):
            yield index


def extract_topic_starts(
    raw: str, ordered: Sequence[MessageRecord],
) -> tuple[str, tuple[int | None, ...]]:
    """Resolve one unambiguous trailing marker per heading, using the exact model input order."""
    lines = raw.splitlines()
    starts: list[int | None] = []
    for index in heading_indexes(lines):
        line = lines[index].rstrip()
        match = _START.search(line)
        destination = None
        if match and not _MARKER.search(line, 0, match.start()):
            title = clean_model_text(line[4:match.start()]).strip()
            number = int(match[1])
            if title and not is_group_heading(title) and number <= len(ordered):
                destination = ordered[number - 1].message_id
        starts.append(destination)
    clean = "\n".join(line.rstrip() for line in clean_model_text(raw).splitlines())
    return clean, tuple(starts) if any(starts) else ()
