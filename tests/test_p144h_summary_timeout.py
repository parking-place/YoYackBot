"""1.4.4h: check the timeout passed to the model process for each summary call."""

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
from rating_fakes import candidates
from test_codex_runner import runner as sandbox_runner
from test_p130_rating_judge import BODY, ROWS, TEN, settings
from test_p144g_summary_model import JAB, LEAK, LUNA, TERRA

from yoyackbot.codex import CodexFailure
from yoyackbot.codex_engine import CodexSummaryEngine
from yoyackbot.codex_runner import CodexRunError
from yoyackbot.domain import SummaryMode


def recording_engine(tmp_path, monkeypatch, answers, *, barrier=None, **extra):
    config = settings(tmp_path, **extra)
    runner = replace(sandbox_runner(tmp_path), timeout_seconds=config.codex_timeout_seconds)
    replies = iter(answers)
    calls = []

    async def invoke(command, _prompt, _env, timeout, _limit):
        calls.append((command[command.index("--model") + 1], timeout))
        answer = next(replies)
        if barrier is not None:
            await barrier.wait()
        if isinstance(answer, CodexFailure):
            raise CodexRunError(answer)
        output_dir = next(
            command[i + 1] for i, flag in enumerate(command)
            if flag == "--bind" and command[i + 2] == "/output"
        )
        output = Path(output_dir) / "final.txt"
        output.write_text(answer, encoding="utf-8")
        return 0, b"", b""

    monkeypatch.setattr("yoyackbot.codex_runner._invoke", invoke)
    return CodexSummaryEngine(config, runner), calls


@pytest.mark.parametrize(("mode", "seconds"), [
    (SummaryMode.SHORT, 120), (SummaryMode.LONG, 240), (SummaryMode.DETAILED, 360),
])
def test_default_body_timeout_by_detail(tmp_path, monkeypatch, mode, seconds):
    engine, calls = recording_engine(tmp_path, monkeypatch, [BODY])
    result = asyncio.run(engine.summarize(ROWS, mode=mode, request_note="평가 빼줘"))
    assert result.text == BODY
    assert calls == [(TERRA, seconds)]


@pytest.mark.parametrize(("mode", "seconds"), [
    (SummaryMode.LONG, 74), (SummaryMode.DETAILED, 111),
])
@pytest.mark.parametrize("rejected", [LEAK, JAB])
def test_correction_and_model_fallback_keep_custom_body_timeout(
    tmp_path, monkeypatch, mode, seconds, rejected,
):
    engine, calls = recording_engine(
        tmp_path, monkeypatch, [rejected, CodexFailure.MODEL, BODY],
        YOYACK_CODEX_TIMEOUT_SECONDS="37",
    )
    result = asyncio.run(engine.summarize(ROWS, mode=mode, request_note="평가 빼줘"))
    assert (result.text, result.model) == (BODY, LUNA)
    assert calls == [(TERRA, seconds), (TERRA, seconds), (LUNA, seconds)]


def test_candidates_judge_and_regeneration_keep_base_timeout(tmp_path, monkeypatch):
    engine, calls = recording_engine(
        tmp_path, monkeypatch,
        [BODY, candidates(*TEN[:2]), "비슷함: 1, 2\n선택: 없음", candidates(TEN[8])],
        YOYACK_CODEX_CONCURRENCY="1", YOYACK_CODEX_TIMEOUT_SECONDS="37",
    )
    result = asyncio.run(engine.summarize(ROWS, mode=SummaryMode.DETAILED))
    assert result.rating == "regenerated"
    assert calls == [(TERRA, 111), (TERRA, 37), (TERRA, 37), (TERRA, 37)]


def test_concurrent_modes_have_independent_timeouts(tmp_path, monkeypatch):
    engine, calls = recording_engine(
        tmp_path, monkeypatch, [BODY] * 3, barrier=asyncio.Barrier(3),
        YOYACK_CODEX_CONCURRENCY="3", YOYACK_CODEX_TIMEOUT_SECONDS="37",
    )

    async def scenario():
        async with asyncio.timeout(5):
            await asyncio.gather(*(
                engine.summarize(ROWS, mode=mode, request_note="평가 빼줘")
                for mode in SummaryMode
            ))

    asyncio.run(scenario())
    assert sorted(calls) == [(TERRA, 37), (TERRA, 74), (TERRA, 111)]
    assert engine.runner.timeout_seconds == 37


def test_timeout_does_not_trigger_model_fallback(tmp_path, monkeypatch):
    engine, calls = recording_engine(tmp_path, monkeypatch, [CodexFailure.TIMEOUT])
    with pytest.raises(CodexRunError) as raised:
        asyncio.run(engine.summarize(ROWS, mode=SummaryMode.DETAILED, request_note="평가 빼줘"))
    assert raised.value.kind is CodexFailure.TIMEOUT
    assert calls == [(TERRA, 360)]
