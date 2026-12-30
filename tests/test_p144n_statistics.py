"""Public speech statistics come exclusively from the selected member's messages."""

from datetime import UTC, datetime, timedelta

import pytest

from yoyackbot.domain import MessageRecord
from yoyackbot.style_statistics import quick_flags, statistics
from yoyackbot.summary_format import utf16_length

NOW = datetime(2026, 12, 20, tzinfo=UTC)


def rows(texts, times=None):
    if times is None:
        times = range(len(texts))
    return [
        MessageRecord(i, 11, 22, 33, "미공개", text, NOW + timedelta(seconds=second))
        for i, (text, second) in enumerate(zip(texts, times, strict=True), 1)
    ]


def test_counts_and_percentages_use_all_messages_including_the_first():
    sample = rows(["아니 어디?", "잠만", "아니 이건 맞지ㅋㅋㅋㅋ", "근데요？"], [1, 3, 7, 88])
    report = statistics(sample)
    assert report.startswith("📊 **말버릇 통계**\n")
    assert "평균 **6.0자**" in report and "10자 이하 **3개** (75.0%)" in report
    assert "첫마디 `아니` **2개** (50.0%)" in report
    assert "`ㅋㅋ` 포함 **1개** (25.0%)" in report
    assert "`잠만` 한마디 **1개** (25.0%)" in report
    assert "물음표 포함 **2개** (50.0%)" in report
    assert "본인 직전 메시지 후 15초 이내 **2개** (50.0%)" in report
    assert "📖 **자주 쓰는 표현** · 포함 메시지 수\n`아니` 2개" in report


def test_quick_flags_have_inclusive_bounds_and_no_pre_sample_assumption():
    sample = rows(["넵"] * 5, [0, 0, 15, 30.000001, 20])
    assert quick_flags(sample) == [False, True, True, False, False]
    assert "15초 이내 **2개** (40.0%)" in statistics(sample)
    assert "15초 이내 **0개** (0.0%)" in statistics(sample[:1])
    assert quick_flags([]) == []
    with pytest.raises(ValueError):
        statistics([])


def test_expression_ranking_counts_each_message_once_and_respects_word_boundaries():
    text = "아니 아니 아니ㅋㅋㅋㅋ 근데 ㄹㅇㅋㅋ ㅇㅇ 에바, 잠만!"
    sample = rows([text, text, "근데 근데", "근데", "ㅋㅋㅋㅋ", "아니면 근데도 ㄹㅇㄴ ㅇㅇㄴ 에바역 잠만보"])
    report = statistics(sample)
    entries = report.splitlines()[-1].split(" · ")
    assert entries[:2] == ["`근데` 4개", "`ㅋㅋ` 3개"]
    assert set(entries[2:]) == {"`아니` 2개", "`ㄹㅇ` 2개", "`ㅇㅇ` 2개", "`에바` 2개", "`잠만` 2개"}
    assert "첫마디 `아니` **2개**" in report
    assert "한마디" not in report


def test_links_mentions_usernames_and_unlisted_text_never_become_examples():
    hidden = (
        "https://example.org/아니?ㅋㅋ=1 discord.gg/근데 www.example.org/잠만 "
        "<@!123456789> <:에바:12345> <a:ㄹㅇ:12345> @ㅇㅇ 넵@example.org 미공개"
    )
    report = statistics(rows([hidden, hidden, "미공개", "미공개"]))
    assert "첫마디 목록과 일치 **0개** (0.0%)" in report
    assert "물음표 포함 **0개**" in report and "`ㅋㅋ` 포함 **0개**" in report
    assert "두 메시지 이상" in report
    assert not any(token in report for token in (
        "@", "12345", "example", "미공개", "아니", "근데", "잠만", "에바", "ㄹㅇ", "ㅇㅇ", "넵",
    ))


def test_statistics_use_original_character_counts_and_the_unclipped_middle():
    text = "가" * 1200 + " 근데? ㄹㅇ ㅋㅋ " + "나" * 1200
    report = statistics(rows([text] * 2))
    assert f"평균 **{len(text)}.0자**" in report
    assert "물음표 포함 **2개**" in report and "`근데` 2개" in report
    emoji = statistics(rows(["🙂" * 10, "🙂" * 11]))
    assert "평균 **10.5자**" in emoji and "10자 이하 **1개** (50.0%)" in emoji


def test_large_sample_fits_discord_budget_with_seven_ranked_expressions_and_reply():
    text = "아 맞다 근데요 ㄹㅇ 아니 혹시 진짜 ㅋㅋ 맞지 솔직히 잠만 일단 오케이?"
    sample = rows([text] * 1999 + ["넵"])
    report = statistics(sample)
    assert "첫마디 `아 맞다` **1,999개**" in report
    assert "`넵` 한마디 **1개**" in report
    assert len(report.splitlines()[-1].split(" · ")) == 7
    assert utf16_length(report) <= 440
    assert statistics(sample) == report
