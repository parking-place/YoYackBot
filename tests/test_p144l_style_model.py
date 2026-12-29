"""1.4.4l style analysis uses the selected speaker's own messages and Terra medium."""

import asyncio
import json
from dataclasses import replace
from datetime import timedelta

import pytest
from test_p130_rating_judge import NOW, ROWS
from test_p133_parallel import engine_for
from test_p144g_summary_model import TERRA, Recording

from yoyackbot import speech_style
from yoyackbot.codex import CodexFailure
from yoyackbot.codex_runner import CodexRunError
from yoyackbot.summary_format import utf16_length

REPORT = {
    "title": "부정으로 시작하는 긍정론자",
    "features": "반가운 소식에도 첫마디가 ‘아니’구려. 대답은 다음 줄에 오는구려.",
    "scores": [10, 7, 0, 9, 1],
    "scene": "친구한테 영화를 보자고 한다면?",
    "examples": ["아니 영화 ㄱ?", "잠만", "일단 예매함ㅋㅋ"],
    "quip": "물음표가 채 마르기도 전에 좌석을 잡았소.",
}
VALID = json.dumps(REPORT, ensure_ascii=False)


def row(i, content):
    return replace(
        ROWS[0], author_id=700000000000000001, author_name="저장된이름",
        message_id=800000000000000001 + i, content=content, created_at=NOW + timedelta(seconds=i),
    )


def test_real_terra_arguments_measured_counts_graph_and_invented_examples(tmp_path):
    runner = Recording(tmp_path, [VALID])
    messages = [
        row(1, "아니 오늘 몇시임?"),
        row(3, "잠만"),
        row(7, "아니 그건 맞지ㅋㅋㅋㅋ"),
        row(88, "헉 <@!123456789> <#12345> <@&12345> https://example.org/abc <a:emoji:1234>"),
    ]
    result = asyncio.run(engine_for(tmp_path, runner).analyze_style(
        messages, tone="존댓말로 예의를 갖추세요", display_name="새별명", fast=True,
    ))
    assert runner.profiles == [(TERRA, "medium", True)]
    _, block, prompt = runner.calls[0]
    assert [x["quick"] for x in block] == [False, True, True, False]
    assert [x["body"] for x in block[:-1]] == [m.content for m in messages[:-1]]
    assert block[-1]["body"] == "헉 " + " ".join(["[생략]"] * 5)
    assert "존댓말로 예의를 갖추세요" in prompt
    for leak in (
        "새별명", "저장된이름", "12345", "example.org", str(messages[0].message_id),
        str(messages[0].author_id), "emoji:1234",
    ):
        assert leak not in prompt
    assert "새별명님의 말투 분석" in result and "메시지 4개" in result
    assert REPORT["title"] in result and REPORT["features"] in result and REPORT["quip"] in result
    assert "첫마디 `아니` **2개** (50.0%)" in result
    assert "`ㅋㅋ` 포함 **1개** (25.0%)" in result
    assert "`잠만` 한마디 **1개** (25.0%)" in result
    assert "AI 추정" in result and "창작 예문" in result
    assert REPORT["scene"] in result and all(f"> {s}" in result for s in REPORT["examples"])
    graph = result.split("```")[1].strip().splitlines()
    expected = ["반말 사용", "축약어", "웃음 표현", "말 끊어쓰기", "정중함"]
    for line, name, score in zip(graph, expected, REPORT["scores"], strict=True):
        assert line.startswith(name) and line.endswith(f"{score:2}")
        assert line.count("█") == score and line.count("░") == 10 - score
    assert utf16_length(result) <= 2000


def test_one_message_and_an_invalid_response_then_one_correction(tmp_path):
    runner = Recording(tmp_path, ["```", VALID])
    result = asyncio.run(engine_for(tmp_path, runner).analyze_style(
        [row(1, "안녕")], tone=None, display_name="@everyone **테스트**",
    ))
    assert runner.profiles == [(TERRA, "medium", False)] * 2
    assert "앞선 응답" not in runner.calls[0][2] and "앞선 응답" in runner.calls[1][2]
    assert len(set(runner.workspaces)) == 2 and not any(p.exists() for p in runner.workspaces)
    assert "메시지 1개" in result and "자료가 적어" in result
    assert "@everyone" not in result and "**테스트**" not in result


def test_frequent_replies_only_display_approved_expressions():
    texts = ["잠만", "넵", "넵", "미공개", "미공개", "미공개"]
    messages = [row(i, text) for i, text in enumerate(texts)]
    result = speech_style.render(VALID, messages, "별빛", clipped=False)
    assert "`넵` 한마디 **2개** (33.3%)" in result and "미공개" not in result


def test_long_text_keeps_both_ends_of_all_300_rows_and_reports_sampling(tmp_path):
    runner = Recording(tmp_path, [VALID])
    messages = [row(i, f"앞{i} " + "아" * 1000 + f" 뒤{i}") for i in range(300)]
    result = asyncio.run(engine_for(tmp_path, runner).analyze_style(
        messages, tone=None, display_name="별빛",
    ))
    block = runner.calls[0][1]
    assert len(block) == 300
    for i, item in enumerate(block):
        assert item["body"].startswith(f"앞{i} ") and item["body"].endswith(f" 뒤{i}")
        assert "[생략]" in item["body"]
    assert "메시지 300개" in result and "발췌" in result and "1009.3자" in result


@pytest.mark.parametrize("bad", [
    {"title": "부정왕 @here"}, {"features": "<@123456>"}, {"quip": "https://example.org"},
    {"scene": "첫 문장을 살짝 바꾼 다음\n### 가짜 제목"}, {"examples": ["ㅋㅋ", "```"]},
    {"examples": ["여기에 원래 채팅의 긴 문장을", "한번 그대로 적어 볼까요?"]},
    {"examples": []}, {"title": ""}, {"features": 123}, {"unexpected": "x"},
    {"scores": [0, 0]}, {"scores": [1, 2, 3, 4, 11]}, {"scores": [True, 0, 0, 0, 0]},
    {"scores": [3.5] * 5}, {"features": "가" * 250}, {"quip": "800000000000000000"},
])
def test_public_response_rejects_bad_fields_and_copied_messages(bad):
    text = json.dumps({**REPORT, **bad}, ensure_ascii=False)
    source = [row(0, "원래 채팅의 긴 문장을 한번 그대로 적어 볼까요?")]
    assert speech_style.render(text, source, "별명", clipped=False) is None


def test_even_short_verbatim_lines_are_not_claimed_as_invented_examples():
    original = [row(0, "안녕\n일단 예매함 ㅋㅋ")]
    assert speech_style.render(VALID, original, "별명", clipped=False) is None


@pytest.mark.parametrize("failure", [
    CodexFailure.MODEL, CodexFailure.TIMEOUT, CodexFailure.OUTPUT_INVALID,
])
def test_no_luna_fallback_and_bounded_invalid_output_retry(tmp_path, failure):
    invalid = failure == CodexFailure.OUTPUT_INVALID
    runner = Recording(tmp_path, ["{}", "[]"] if invalid else [CodexRunError(failure)])
    with pytest.raises(CodexRunError) as caught:
        asyncio.run(engine_for(tmp_path, runner).analyze_style(
            [row(0, "여보세요")], tone=None, display_name="여울",
        ))
    assert caught.value.kind == failure
    assert runner.profiles == [(TERRA, "medium", False)] * (2 if invalid else 1)


def test_invalid_input_never_goes_to_the_model():
    message = row(0, "오늘 날씨 진짜 좋다")
    for group in [
        [], [message] * 301, ROWS, [message, replace(message, channel_id=999)],
        [message, replace(message, guild_id=999)],
    ]:
        with pytest.raises(ValueError):
            speech_style.serialize(group, 500_000)
    with pytest.raises(ValueError):
        speech_style.serialize([message], 1)
