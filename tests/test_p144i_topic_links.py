"""Only selected messages can supply a topic's clickable start time."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from rating_fakes import candidates
from test_p130_rating_judge import NOW, OWN, TEN, Runner, settings, workflow_context
from test_p144g_summary_model import LEAK

from yoyackbot.codex_engine import CodexSummaryEngine
from yoyackbot.domain import MessageRecord, RangeRequest, RequestKind, SummaryMode, SummaryRequest
from yoyackbot.input_files import serialize_conversation
from yoyackbot.summary_format import format_summary, range_header, utf16_length

KST = ZoneInfo("Asia/Seoul")
START = datetime(2026, 12, 25, 11, tzinfo=UTC)
RANGE = RangeRequest(RequestKind.TIME, START + timedelta(hours=1), start=START)
GAME = MessageRecord(760000000000000001, 1, 2, 7, "가람", "대회는 토요일 어때요?",
                     START + timedelta(minutes=1))
MEAL = MessageRecord(760000000000000002, 1, 2, 8, "나래", "저녁은 떡볶이 먹죠",
                     START + timedelta(minutes=14))
REPLY = MessageRecord(760000000000000003, 1, 2, 8, "나래", "토요일 좋아요",
                      MEAL.created_at, is_reply=True, reply_to_message_id=GAME.message_id)
# The reply and the meal share a timestamp. Snowflake order breaks the tie.
SELECTED = (REPLY, GAME, MEAL)
BASE = "https://discord.com/channels/1/2/"
GAME_TITLE = "### 🎮 대회"
MEAL_TITLE = "### 🍜 저녁 메뉴"
GAME_BODY = f"{GAME_TITLE} [[start:1]]\n토요일을 제안했소."
MEAL_BODY = f"{MEAL_TITLE} [[start:2]]\n떡볶이를 제안했소."


def summarize(tmp_path, *answers, selected=SELECTED, note="평가 빼줘"):
    runner = Runner(answers)
    engine = CodexSummaryEngine(settings(tmp_path), runner)
    return asyncio.run(engine.summarize(selected, request_note=note))


def render(result, selected=SELECTED, request=RANGE):
    return "\n".join(format_summary(request, selected, result, KST, guild_id=1, channel_id=2))


@pytest.mark.parametrize("mode", list(SummaryMode))
def test_numbered_rows_and_links_follow_source_order_even_if_topics_are_reordered(tmp_path, mode):
    trigger = replace(GAME, message_id=GAME.message_id - 1, content="!!요약좀")
    rows = (*SELECTED, trigger)
    answer = f"{MEAL_BODY}\n\n{GAME_BODY}\n\n{OWN}"
    runner = Runner([answer], [candidates(*TEN[:2])], ["비슷함: 없음\n선택: 1"])
    engine = CodexSummaryEngine(settings(tmp_path), runner)
    result = asyncio.run(engine.summarize(rows, mode=mode, trigger_message_id=trigger.message_id))
    assert result.request_message_count == 3 and result.rating == "picked"
    assert sorted(runner.kinds) == ["cands", "judge", "summary"]
    blocks = {kind: block for kind, block, _ in runner.calls}
    messages = blocks["summary"][1:]
    assert [(m["n"], m["body"]) for m in messages] == [
        (1, GAME.content), (2, MEAL.content), (3, REPLY.content),
    ]
    assert messages[2]["reply_to"] == messages[0]["id"] == "M1"
    assert all(str(row.message_id) not in prompt for row in rows for _, _, prompt in runner.calls)
    assert "[[start:" not in result.text and BASE not in result.text
    plain = f"{MEAL_TITLE}\n떡볶이를 제안했소.\n\n{GAME_TITLE}\n토요일을 제안했소."
    assert {"type": "summary", "body": plain} in blocks["judge"]
    text = render(result)
    assert text.count(BASE) == 2
    assert f"{MEAL_TITLE} [20:14]({BASE}{MEAL.message_id})" in text.splitlines()
    assert f"{GAME_TITLE} [20:01]({BASE}{GAME.message_id})" in text.splitlines()


def test_numbering_keeps_the_original_input_budget():
    args = {"channel_name": "합성", "range_label": "한 시간", "trigger_message_id": None}
    old = serialize_conversation(SELECTED, **args, max_bytes=10000)
    numbered = serialize_conversation(SELECTED, **args, max_bytes=len(old), number_messages=True)
    assert len(numbered) <= len(old)


def test_only_app_generated_links_are_rendered_even_if_the_model_provides_urls(tmp_path):
    spoof = "https://discord.com/channels/7/8/9"
    runner = Runner([f"{GAME_BODY}\n[시작]({spoof}) <https://example.org/path>"],
                    [candidates(f"{TEN[0]} [[start:1]]", TEN[1])], ["비슷함: 없음\n선택: 1"])
    engine = CodexSummaryEngine(settings(tmp_path), runner)
    result = asyncio.run(engine.summarize(SELECTED))
    judge = next(prompt for kind, _, prompt in runner.calls if kind == "judge")
    for text in (judge, result.text):
        assert "[[start:" not in text and spoof not in text and "example.org" not in text
    text = render(result)
    assert text.count("https://") == 1 and f"({BASE}{GAME.message_id})" in text


def test_multi_day_count_uses_kst_dates_even_when_emoji_are_removed(tmp_path):
    rows = (replace(GAME, created_at=GAME.created_at - timedelta(days=1)), MEAL)
    result = summarize(tmp_path, f"{GAME_BODY}\n\n{MEAL_BODY}", selected=rows,
                       note="이모지 빼고 평가 빼줘")
    text = render(result, rows, RangeRequest(RequestKind.COUNT, RANGE.accepted_at, count=2))
    assert "🎮" not in text and "🍜" not in text
    assert f"### 대회 [12/24 20:01]({BASE}{GAME.message_id})" in text
    assert f"### 저녁 메뉴 [12/25 20:14]({BASE}{MEAL.message_id})" in text


def test_only_the_selected_destination_survives_final_text_cleanup(tmp_path):
    text = render(summarize(
        tmp_path, GAME_BODY + "\nht[[start:1]]tps://example.org/out ht🥪tps://example.org/out "
        "discord.com/channels/3/5/7", note="이모지 빼고 평가 빼줘",
    ))
    assert text.count("discord.com") == 1 and f"({BASE}{GAME.message_id})" in text
    assert "example.org" not in text


@pytest.mark.parametrize("suffix", [
    "", " [[start:0]]", " [[start:4]]", " [[start:-1]]", " [[start:M1]]", " [[start:?]]",
    " [[start:1]] [[start:2]]", f" [[start:{GAME.message_id}]]",
    pytest.param(" [[start:" + "9" * 5000 + "]]", id="oversized"),
])
def test_unknown_or_ambiguous_start_only_omits_that_link(tmp_path, suffix):
    result = summarize(tmp_path, f"{GAME_TITLE}{suffix}\n토요일에 만나요.\n\n{MEAL_BODY}")
    text = render(result)
    assert "[[start:" not in result.text and GAME_TITLE in text and "토요일에 만나요." in text
    assert text.count(BASE) == 1 and f"{MEAL_TITLE} [20:14]({BASE}{MEAL.message_id})" in text


def test_groups_fences_quotes_and_body_markers_do_not_receive_links(tmp_path):
    result = summarize(tmp_path, (
        "```\n### 예시 [[start:1]]\n```\n> ### 인용 [[start:1]]\n"
        "### ✅ 결정 난 거 [[start:1]]\n- 토요일로 확정했소. [[start:1]]\n"
        "### ⏳ 진행 중인 거 [[start:1]]\n장소를 묻고 있소.\n\n"
        f"{MEAL_BODY}\n> ↳ _메뉴가 푸짐하구려._ [[start:1]]"
    ))
    text = render(result)
    assert "[[start:" not in text and text.count(BASE) == 1
    assert f"{MEAL_TITLE} [20:14]({BASE}{MEAL.message_id})" in text


JAB = GAME_BODY + "\n↳ *또 질질 끄는구려.*"
INVALID = f"{GAME_TITLE} [[start:1]]\n{LEAK}"


@pytest.mark.parametrize(("first", "retry", "accepted"), [
    (INVALID, MEAL_BODY, MEAL), (JAB, MEAL_BODY, MEAL), (JAB, INVALID.replace(":1]]", ":2]]"), GAME),
])
def test_retry_keeps_only_the_accepted_body_start(tmp_path, first, retry, accepted):
    text = render(summarize(tmp_path, first, retry))
    assert text.count(BASE) == 1 and f"({BASE}{accepted.message_id})" in text


@pytest.mark.parametrize("selection", [
    (MEAL,), (replace(GAME, guild_id=7), MEAL), (replace(GAME, channel_id=8), MEAL),
])
def test_renderer_rechecks_membership_and_channel(tmp_path, selection):
    text = render(summarize(tmp_path, GAME_BODY), selection)
    assert GAME_TITLE in text and "discord.com" not in text


def test_renderer_does_not_link_to_the_trigger(tmp_path):
    result = summarize(tmp_path, GAME_BODY)
    text = render(result, request=replace(RANGE, trigger_message_id=GAME.message_id))
    assert GAME_TITLE in text and "discord.com" not in text


def test_omit_link_when_even_the_link_alone_cannot_fit(tmp_path):
    result = summarize(tmp_path, GAME_BODY)
    limit = utf16_length(range_header(RANGE, SELECTED, KST)) + 55
    parts = format_summary(RANGE, SELECTED, result, KST, guild_id=1, channel_id=2, limit=limit)
    assert all(utf16_length(part) <= limit for part in parts)
    assert "https" not in "".join(parts) and result.text in "".join(parts)


def test_publisher_delivers_the_link_without_an_embed_or_a_second_send(tmp_path, monkeypatch):
    runner = Runner(["### 🍜 야식 메뉴 [[start:1]]\n라면을 제안했소."])
    workflow, channel, lease, _ = workflow_context(tmp_path, monkeypatch, runner)
    request = SummaryRequest(1, 2, 3, RangeRequest(RequestKind.COUNT, NOW, count=2),
                             request_note="평가 빼줘")
    asyncio.run(workflow.run(request, channel, lease, AsyncMock()))
    channel.send.assert_awaited_once()
    text = channel.send.await_args.args[0]
    assert "### 🍜 야식 메뉴 [20:57](https://discord.com/channels/1/2/1)" in text
    assert channel.send.await_args.kwargs["suppress_embeds"] is True
