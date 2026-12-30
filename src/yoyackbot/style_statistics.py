"""Measure one member's complete messages without publishing arbitrary snippets."""

import re
from collections import Counter
from collections.abc import Sequence
from itertools import pairwise

from yoyackbot.domain import MessageRecord

_OPENERS = {"아니", "근데", "일단", "네네", "혹시", "진짜", "아 맞다", "그럼", "근데요"}
_REPLIES = {
    "잠만", "잠깐", "ㅇㅇ", "ㄱㄱ", "ㅇㅋ", "ㄹㅇ", "ㅇㅈ", "넵", "넹", "네",
    "웅", "응", "엥", "헉", "헐", "와", "오", "왜", "좋아",
}
_EXPRESSIONS = _OPENERS | _REPLIES | {
    "에바", "맞아", "맞지", "뭐야", "그니까", "그래서", "사실", "약간", "그냥", "오히려",
    "솔직히", "진심", "인정", "대박", "아하", "오케이", "ㄷㄷ", "ㄴㄴ",
}
_REACTIONS = ("ㅋㅋ", "ㅎㅎ", "ㅠㅠ", "ㅜㅜ")
_HIDDEN = re.compile(
    r"<(?:[@#]|a?:|/|t:)[^<>\s]+>|(?<!\S)\S*(?:@|://|[a-z0-9]\.[a-z]{2,}\b)\S*",
    re.IGNORECASE,
)
_WORD = re.compile(r"아 맞다(?!\w)|\w+")
_REACTION_RUN = re.compile(r"[ㅋㅎㅠㅜ]+")


def quick_flags(messages: Sequence[MessageRecord]) -> list[bool]:
    """Each flag compares only this member's own timestamps, in sample order."""
    if not messages:
        return []
    return [False] + [
        0 <= (new.created_at - old.created_at).total_seconds() <= 15
        for old, new in pairwise(messages)
    ]


def statistics(messages: Sequence[MessageRecord]) -> str:
    """Counts use the full sample, even when model input needs clipping."""
    total = len(messages)
    if not total:
        raise ValueError("Style statistics require at least one message")
    letters = short = questions = 0
    openers: Counter[str] = Counter()
    replies: Counter[str] = Counter()
    expressions: Counter[str] = Counter()
    for message in messages:
        body = message.content.strip()
        letters += len(body)
        short += len(body) <= 10
        if body in _REPLIES:
            replies[body] += 1
        visible = _HIDDEN.sub(" ", body)
        questions += "?" in visible or "？" in visible
        # Laughter can attach to a word. Other words must match in full (아니 ≠ 아니면).
        words = _REACTION_RUN.sub(" ", visible)
        first = _WORD.match(words)
        if first and first[0] in _OPENERS:
            openers[first[0]] += 1
        found = _EXPRESSIONS.intersection(_WORD.findall(words))
        found.update(reaction for reaction in _REACTIONS if reaction in visible)
        expressions.update(found)

    def metric(label: str, hits: int) -> str:
        return f"{label} **{hits:,}개** ({hits / total:.1%})"

    rows = [
        "📊 **말버릇 통계**",
        f"- 메시지당 평균 **{letters / total:.1f}자** · {metric('10자 이하', short)}",
        "- " + metric("`ㅋㅋ` 포함", expressions["ㅋㅋ"]),
    ]
    if openers:
        word, count = openers.most_common(1)[0]
        rows.append("- " + metric(f"첫마디 `{word}`", count))
    else:
        rows.append("- " + metric("첫마디 목록과 일치", 0))
    rows.append("- " + metric("물음표 포함", questions))
    rows.append("- " + metric("본인 직전 메시지 후 15초 이내", sum(quick_flags(messages))))
    if replies:
        word, count = replies.most_common(1)[0]
        rows.append("- " + metric(f"`{word}` 한마디", count))

    # A set prevents counting repeated matches twice. Resolve ties deterministically.
    ranked = sorted(expressions, key=lambda word: (-expressions[word], word))
    entries = [f"`{word}` {expressions[word]:,}개" for word in ranked[:7] if expressions[word] >= 2]
    rows.extend((
        "", "📖 **자주 쓰는 표현** · 포함 메시지 수",
        " · ".join(entries) or "두 메시지 이상에 나온 집계 대상 표현 없음",
    ))
    return "\n".join(rows)
