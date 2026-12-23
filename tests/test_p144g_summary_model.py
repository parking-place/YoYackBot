"""1.4.4g: verify the actual summary CLI arguments and per-call fallback."""

import asyncio

import pytest
from rating_fakes import candidates
from test_codex_runner import runner as sandbox_runner
from test_p130_rating_judge import BODY, ROWS, TEN, Runner
from test_p133_parallel import engine_for

from yoyackbot.codex import CodexFailure
from yoyackbot.codex_runner import CodexRunError
from yoyackbot.tone_presets import BY_KEY

TERRA = "gpt-6.1-terra"
LUNA = "gpt-6-luna"
LEAK = "- **__P1__**: 라면을 꺼냈소."
JAB = BODY + "\n↳ *또 질질 끄는구려.*"


class Recording(Runner):
    """Build the real command with a low-effort Luna base, then return synthetic answers."""

    def __init__(self, tmp_path, *args):
        super().__init__(*args)
        self.sandbox = sandbox_runner(tmp_path)
        self.profiles = []
        self.workspaces = []

    async def execute(self, workspace, prompt):
        await asyncio.sleep(0)  # let a parallel candidate call enter its own model context
        args = self.sandbox.command(workspace)
        effort = next(x.split("=")[1] for x in args if x.startswith("model_reasoning_effort="))
        self.profiles.append((args[args.index("--model") + 1], effort, 'service_tier="priority"' in args))
        self.workspaces.append(workspace.directory)
        return await super().execute(workspace, prompt)


@pytest.mark.parametrize(("concurrency", "fast", "tone"), [
    ("1", False, None), ("4", True, BY_KEY["marine"].tone),
])
def test_summary_and_candidate_retries_use_terra_medium_and_judge_uses_low(
    tmp_path, concurrency, fast, tone,
):
    runner = Recording(tmp_path, [LEAK, BODY], [candidates(*TEN[:2]), candidates(TEN[8])],
                       ["비슷함: 1, 2\n선택: 없음"])
    engine = engine_for(tmp_path, runner, concurrency)
    result = asyncio.run(engine.summarize(ROWS, fast=fast, tone=tone))
    assert (result.model, result.rating) == (TERRA, "regenerated")
    assert sorted(runner.kinds) == ["cands", "cands", "judge", "summary", "summary"]
    assert runner.profiles == [
        (TERRA, "low" if kind == "judge" else "medium", fast) for kind in runner.kinds
    ]


@pytest.mark.parametrize(("answers", "models", "body", "accepted"), [
    ([CodexFailure.MODEL, BODY], [TERRA, LUNA], BODY, LUNA),
    ([LEAK, CodexFailure.MODEL, BODY], [TERRA, TERRA, LUNA], BODY, LUNA),
    ([CodexFailure.MODEL, LEAK, BODY], [TERRA, LUNA, TERRA], BODY, TERRA),
    # A failed quality correction leaves the first usable body and its original model.
    ([JAB, CodexFailure.MODEL, LEAK], [TERRA, TERRA, LUNA], JAB, TERRA),
])
def test_result_reports_the_model_that_wrote_the_accepted_body(
    tmp_path, answers, models, body, accepted,
):
    runner = Recording(tmp_path, [
        CodexRunError(item) if isinstance(item, CodexFailure) else item for item in answers
    ])
    engine = engine_for(tmp_path, runner)
    result = asyncio.run(engine.summarize(ROWS, request_note="평가 빼줘", fast=True))
    assert (result.text, result.model) == (body, accepted)
    assert runner.profiles == [(model, "medium", True) for model in models]
    assert len(set(runner.workspaces)) == len(models)
    assert not any(path.exists() for path in runner.workspaces)
    assert all(records == runner.calls[0][1] for _, records, _ in runner.calls)


def test_rating_fallback_is_per_call_and_does_not_relabel_the_body(tmp_path):
    runner = Recording(tmp_path, [BODY], [CodexRunError(CodexFailure.MODEL), candidates(*TEN)],
                       [CodexRunError(CodexFailure.MODEL), "비슷함: 없음\n선택: 2"])
    result = asyncio.run(engine_for(tmp_path, runner, "1").summarize(ROWS))
    assert (result.model, result.rating) == (TERRA, "picked")
    assert runner.profiles == [
        (TERRA, "medium", False), (TERRA, "medium", False), (LUNA, "medium", False),
        (TERRA, "low", False), (LUNA, "low", False),
    ]


def test_concurrent_self_roast_keeps_its_luna_settings(tmp_path):
    runner = Recording(tmp_path, [BODY, BODY])
    engine = engine_for(tmp_path, runner)

    async def scenario():
        await asyncio.gather(
            engine.summarize(ROWS, request_note="평가 빼줘", fast=True),
            engine.self_roast(ROWS, "셀프디스"),
        )

    asyncio.run(scenario())
    assert sorted(runner.profiles) == [(LUNA, "low", False), (TERRA, "medium", True)]


@pytest.mark.parametrize("kind", list(CodexFailure))
def test_only_a_model_error_can_fall_back_and_only_once(tmp_path, kind):
    runner = Recording(tmp_path, [CodexRunError(kind), CodexRunError(kind)])
    with pytest.raises(CodexRunError) as raised:
        asyncio.run(engine_for(tmp_path, runner).summarize(ROWS, request_note="평가 빼줘"))
    assert raised.value.kind is kind
    models = [TERRA, LUNA] if kind is CodexFailure.MODEL else [TERRA]
    assert runner.profiles == [(model, "medium", False) for model in models]
