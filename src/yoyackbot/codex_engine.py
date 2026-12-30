"""Summarize request-scoped message records through the pinned Codex CLI."""

import asyncio
import dataclasses
import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Self

from yoyackbot import praise, speech_style
from yoyackbot.codex import (
    SUMMARY_EFFORT,
    TERRA_MODEL,
    CodexContract,
    CodexContractError,
    CodexFailure,
)
from yoyackbot.codex_runner import CodexRunError, SandboxedCodex, call_effort, call_model, fast_tier
from yoyackbot.config import Settings
from yoyackbot.domain import MessageRecord, SummaryMode, SummaryResult
from yoyackbot.idiom import (
    IDIOM_SELECT_PROMPT,
    IdiomFailed,
    IdiomResult,
    idiom_candidates_prompt,
    idiom_line,
)
from yoyackbot.idiom import parse_candidates as parse_idiom_candidates
from yoyackbot.idiom import parse_choice as parse_idiom_choice
from yoyackbot.input_files import (
    InputWorkspace,
    message_keys,
    ordered_messages,
    serialize_conversation,
    with_data,
)
from yoyackbot.output_quality import (
    OutputIssue,
    inspect_output,
    name_underline,
    narrator_mocks_ongoing,
    rating_issue,
    split_rating,
    strip_emoji,
    summary_body_missing,
    topic_critique,
)
from yoyackbot.parser import wants_no_emoji, wants_no_rating, wants_refusal_notice
from yoyackbot.rating_pool import (
    filter_candidates,
    parse_candidates,
    parse_judgement,
    usable_rating,
)
from yoyackbot.speaker_names import speaker_labels
from yoyackbot.summary_prompt import (
    REFUSAL_NOTICE,
    prompt_for,
    rating_candidates_prompt,
    rating_judge_prompt,
)
from yoyackbot.timing import codex_call
from yoyackbot.topic_links import clean_model_text, extract_topic_starts

LOGGER = logging.getLogger(__name__)

# The judge and idiom pick stay at low. Generation uses the same effort on fallback.
LOW_EFFORT_CALLS = frozenset({"judge", "idiom_select"})
# Style analysis, including a format correction, is independent of summary density.
HIGH_EFFORT_CALLS = frozenset({"notices", "style", "style_retry"})
# Diet reviews, weekly advice and reply praise always use medium, regardless of the base effort.
MEDIUM_EFFORT_CALLS = frozenset({"diet", "diet_week", "praise", "praise_retry"})
GENERATION_CALLS = frozenset({
    "summary", "summary_retry", "candidates", "candidates_retry",
})
# Only the body grows with the requested density. Each attempt gets its own CLI timeout.
BODY_TIMEOUT_MULTIPLIER = {
    SummaryMode.SHORT: 1,
    SummaryMode.LONG: 2,
    SummaryMode.DETAILED: 3,
}
# Fixed instructions, notes and quoted request/tone around the data block (well above today's).
PROMPT_ALLOWANCE_BYTES = 65_536


class ModelSlots:
    """The engine's concurrent model runs. 1.3.3: a summary may borrow one more slot for its
    rating candidates, but only without waiting and only while another slot stays free, so a
    borrowed slot never makes another channel's request wait."""

    def __init__(self, capacity: int) -> None:
        self.capacity = capacity
        self.busy = 0
        self._semaphore = asyncio.Semaphore(capacity)

    async def __aenter__(self) -> None:
        await self._semaphore.acquire()
        self.busy += 1

    async def __aexit__(self, *_exc: object) -> None:
        self.release()

    def try_borrow(self) -> bool:
        if self.capacity - self.busy < 2 or self._semaphore.locked():
            return False
        # Free and nobody waiting: acquiring cannot suspend, so the check above still holds.
        self._semaphore._value -= 1
        self.busy += 1
        return True

    def release(self) -> None:
        self.busy -= 1
        self._semaphore.release()


@dataclass(frozen=True)
class CodexSummaryEngine:
    settings: Settings
    runner: SandboxedCodex
    _slots: ModelSlots = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_slots", ModelSlots(self.settings.codex_concurrency))

    @classmethod
    def from_settings(cls, settings: Settings) -> Self:
        contract = CodexContract.from_settings(settings)
        if not contract.version_matches():
            raise CodexContractError("Pinned Codex CLI version is unavailable")
        if not contract.authentication_ready(settings.codex_auth_directory):
            raise CodexContractError("Codex model account is not authenticated")
        return cls(settings, SandboxedCodex(
            contract, settings.codex_auth_directory / "auth.json",
            timeout_seconds=settings.codex_timeout_seconds,
            max_output_bytes=settings.max_output_bytes,
            # 1.3.3 (D11): the data rides in the prompt, so the prompt may carry a full input.
            max_prompt_bytes=settings.max_input_bytes + PROMPT_ALLOWANCE_BYTES,
        ))

    async def summarize(
        self, messages: Sequence[MessageRecord], *, channel_name: str = "현재 채널",
        range_label: str = "요청 범위", trigger_message_id: int | None = None,
        on_input_size: Callable[[int], None] | None = None,
        mode: SummaryMode = SummaryMode.SHORT,
        request_note: str | None = None,
        recent_ratings: Sequence[str] = (),
        tone: str | None = None,
        fast: bool = False,
    ) -> SummaryResult:
        included = ordered_messages(messages, trigger_message_id)
        if not included:
            raise ValueError("Summary requires at least one eligible message")
        data = serialize_conversation(
            included, channel_name=channel_name, range_label=range_label,
            trigger_message_id=trigger_message_id, max_bytes=self.settings.max_input_bytes,
            on_size=on_input_size, request_note=request_note, number_messages=True,
        )
        root = self.settings.input_directory.absolute()
        source_bodies = [item.content for item in included]
        keys = frozenset(message_keys(included).values())
        names = [*speaker_labels(included).values(), *(item.author_name for item in included)]
        skip_rating = request_note is not None and wants_no_rating(request_note)
        early: asyncio.Task[list[str] | None] | None = None
        async with self._slots, fast_tier(fast):
            if not skip_rating and self._slots.try_borrow():
                # 1.3.3 user decision 4: rating candidates start with the summary when a slot is
                # free; they read the conversation and recent ratings, not the summary.
                early = asyncio.create_task(self._borrowed_candidates(
                    root, data, recent_ratings, source_bodies, names, keys, request_note, tone,
                ))
            try:
                return await self._summarize_in_slot(
                    root, data, included, mode, request_note, tone, recent_ratings,
                    source_bodies, keys, names, skip_rating, early,
                )
            finally:
                if early is not None and not early.done():
                    early.cancel()
                if early is not None:
                    await asyncio.gather(early, return_exceptions=True)

    async def _borrowed_candidates(
        self, root: Path, data: bytes, recent: Sequence[str], source_bodies: Sequence[str],
        names: Sequence[str], keys: frozenset[str], note: str | None, tone: str | None,
    ) -> list[str] | None:
        try:
            return await self._candidates(
                root, data, _recent_lines(recent), source_bodies, names, keys, note,
                regenerate=False, tone=tone,
            )
        finally:
            self._slots.release()

    async def _summarize_in_slot(
        self, root: Path, data: bytes, included: Sequence[MessageRecord], mode: SummaryMode,
        request_note: str | None, tone: str | None, recent_ratings: Sequence[str],
        source_bodies: Sequence[str], keys: frozenset[str], names: Sequence[str],
        skip_rating: bool, early: "asyncio.Task[list[str] | None] | None",
    ) -> SummaryResult:
        async def generate(label: str, **retry: bool) -> tuple[str, str, tuple[int | None, ...]]:
            prompt = prompt_for(
                mode, note=request_note, skip_rating=skip_rating, tone=tone, **retry,
            )
            raw, model = await self._summary_call(label, root, data, prompt, mode=mode)
            text, starts = extract_topic_starts(raw, included)
            return text, model, starts

        result, body_model, starts = await generate("summary")
        issue = summary_issue(result, source_bodies, keys)
        ongoing = "none"
        if issue in (
            OutputIssue.SPEAKER_KEY, OutputIssue.HATE_TERM, OutputIssue.NO_BODY,
            OutputIssue.MESSAGE_KEY,
        ):
            result, body_model, starts = await generate(
                "summary_retry",
                speaker_retry=issue is OutputIssue.SPEAKER_KEY,
                hate_retry=issue is OutputIssue.HATE_TERM,
                message_key_retry=issue is OutputIssue.MESSAGE_KEY,
            )
        elif issue is None and narrator_mocks_ongoing(split_rating(result)[0]):
            ongoing = "retried"
            retried, retry_model, retry_starts = await generate("summary_retry", ongoing_retry=True)
            if summary_issue(retried, source_bodies, keys) is None:
                result, body_model, starts = retried, retry_model, retry_starts
        body, rating = split_rating(result)
        if summary_issue(result, source_bodies, keys) is not None:
            # Only an unusable rating may be dropped; a bad body is never published.
            if rating is None or summary_issue(body, source_bodies, keys) is not None:
                raise CodexRunError(CodexFailure.OUTPUT_INVALID)
            rating = None
        elif rating is not None and rating_issue(rating, source_bodies, keys) is not None:
            rating = None
        if (
            request_note is not None and wants_refusal_notice(request_note)
            and REFUSAL_NOTICE not in body
        ):
            body = f"{body}\n\n{REFUSAL_NOTICE}"
        candidates = similar = 0
        if skip_rating:
            rating, status = None, "skipped"
        else:
            # The summary's own line is only a fallback; ten candidates and a judge pick it.
            own = rating if rating is not None and usable_rating(
                rating, source_bodies, names, keys,
            ) else None
            rating, status, candidates, similar = await self._pick_rating(
                root, data, body, source_bodies, names, keys, request_note,
                recent_ratings, own, tone, early,
            )
        text = self._compose(body, rating, request_note)
        if inspect_output(text, source_bodies, keys) is not None:
            # The composed result passes the same checks; a rating that breaks it is left out.
            if rating is None:
                raise CodexRunError(CodexFailure.OUTPUT_INVALID)
            rating, status = None, "missing"
            text = self._compose(body, None, request_note)
            if inspect_output(text, source_bodies, keys) is not None:
                raise CodexRunError(CodexFailure.OUTPUT_INVALID)
        if narrator_mocks_ongoing(text):
            ongoing = "retried_left"
        posted = split_rating(text)[1] if rating is not None else None
        return SummaryResult(
            text, body_model, len(included), status, ongoing, topic_critique(text),
            name_underline(text, list(speaker_labels(included).values())),
            rating_text=posted, rating_candidates=candidates, rating_similar=similar,
            topic_starts=starts,
        )

    async def idiom(
        self, messages: Sequence[MessageRecord], *, channel_name: str = "현재 채널",
        trigger_message_id: int | None = None,
        on_input_size: Callable[[int], None] | None = None,
        fast: bool = False,
    ) -> IdiomResult:
        """`!!말하자면`: four candidates (once more if malformed), then one pick and emoji.

        No tone, rating or request note reaches these calls; at most three calls.
        """
        included = [item for item in messages if item.message_id != trigger_message_id]
        if not included:
            raise ValueError("Idiom requires at least one eligible message")
        data = serialize_conversation(
            included, channel_name=channel_name, range_label="최근 대화",
            trigger_message_id=trigger_message_id, max_bytes=self.settings.max_input_bytes,
            on_size=on_input_size,
        )
        names = [*speaker_labels(included).values(), *(item.author_name for item in included)]
        root = self.settings.input_directory.absolute()
        calls = 0
        async with self._slots, fast_tier(fast):
            found = None
            for retry in (False, True):
                calls += 1
                answer = await self._execute(
                    "idiom_candidates_retry" if retry else "idiom_candidates",
                    InputWorkspace.create(root, data, inline=True),
                    with_data(idiom_candidates_prompt(retry=retry), data),
                )
                found = parse_idiom_candidates(answer, names, salvage=retry)
                if found is not None:
                    break
            if found is None:
                raise IdiomFailed("No valid candidates")
            lines = b"".join(json.dumps(
                {"type": "idiom_candidate", "number": index, "term": item.term, "kind": item.kind},
                ensure_ascii=False,
            ).encode() + b"\n" for index, item in enumerate(found, start=1))
            calls += 1
            picking = data.rstrip(b"\n") + b"\n" + lines
            answer = await self._execute(
                "idiom_select", InputWorkspace.create(root, picking, inline=True),
                with_data(IDIOM_SELECT_PROMPT, picking),
            )
        choice = parse_idiom_choice(answer, len(found))
        if choice is None:
            raise IdiomFailed("Invalid choice")
        picked = found[choice[0] - 1]
        return IdiomResult(
            idiom_line(picked.term, choice[1]), calls,
            sum(item.kind == "idiom" for item in found), sum(item.kind == "word" for item in found),
            picked.kind, len(included),
        )

    async def self_roast(
        self, messages: Sequence[MessageRecord], prompt: str, *, channel_name: str = "현재 채널",
        retry: bool = False, fast: bool = False,
    ) -> str:
        """1.4.2 `/셀프디스`: one call over the caller's own messages only."""
        data = serialize_conversation(
            messages, channel_name=channel_name, range_label="최근 내 발언",
            trigger_message_id=None, max_bytes=self.settings.max_input_bytes,
        )
        root = self.settings.input_directory.absolute()
        async with self._slots, fast_tier(fast):
            return await self._execute(
                "self_roast_retry" if retry else "self_roast",
                InputWorkspace.create(root, data, inline=True), with_data(prompt, data),
            )

    async def praise(self, content: str, *, tone: str | None, fast: bool = False) -> str:
        """One Terra medium answer, with at most one correction for an unusable reply."""
        data = praise.serialize(content, self.settings.max_input_bytes)
        root = self.settings.input_directory.absolute()
        async with self._slots, fast_tier(fast):
            for retry in (False, True):
                answer = await self._execute(
                    "praise_retry" if retry else "praise",
                    InputWorkspace.create(root, data, inline=True),
                    with_data(praise.prompt(tone, retry=retry), data),
                    model=TERRA_MODEL,
                )
                text = praise.validate(answer, content)
                if text is not None:
                    return text
        raise CodexRunError(CodexFailure.OUTPUT_INVALID)

    async def analyze_style(
        self, messages: Sequence[MessageRecord], *, tone: str | None, display_name: str,
        fast: bool = False,
    ) -> speech_style.StyleReport:
        """Analyze one speaker with Terra high. Retry a malformed report once, never switch models."""
        data, clipped = await asyncio.to_thread(
            speech_style.serialize, messages, self.settings.max_input_bytes,
        )
        root = self.settings.input_directory.absolute()
        async with self._slots, fast_tier(fast):
            for retry in (False, True):
                answer = await self._execute(
                    "style_retry" if retry else "style",
                    InputWorkspace.create(root, data, inline=True),
                    with_data(speech_style.prompt(tone, retry=retry, count=len(messages)), data),
                    model=TERRA_MODEL,
                )
                report = await asyncio.to_thread(
                    speech_style.render, answer, messages, display_name, clipped=clipped,
                )
                if report is not None:
                    return report
        raise CodexRunError(CodexFailure.OUTPUT_INVALID)

    async def diet_review(
        self, prompt: str, data: bytes, photos: Sequence[tuple[bytes, str]], *,
        timeout_seconds: float = 300,
    ) -> str:
        """1.4.3: the day's diet posts with their photos attached, one call. Photos take longer,
        so this call may run up to `timeout_seconds`. 1.4.4b: on GPT-6.1 Terra."""
        root = self.settings.input_directory.absolute()

        def workspace() -> InputWorkspace:
            created = InputWorkspace.create(root, data, inline=True)
            try:
                created.add_images(list(photos))
            except BaseException:
                created.close()
                raise
            return created

        runner = self.runner
        if dataclasses.is_dataclass(runner):
            runner = dataclasses.replace(
                runner, timeout_seconds=max(runner.timeout_seconds, timeout_seconds),
            )
        async with self._slots:
            answer, _ = await self._on_terra("diet", workspace, with_data(prompt, data), runner)
            return answer

    async def diet_advice(self, prompt: str, data: bytes) -> str:
        """1.4.4: the week's advice from the bot's daily tallies; text only, no conversation.
        1.4.4b: on GPT-6.1 Terra."""
        root = self.settings.input_directory.absolute()
        async with self._slots:
            answer, _ = await self._on_terra(
                "diet_week", lambda: InputWorkspace.create(root, data, inline=True),
                with_data(prompt, data),
            )
            return answer

    async def _summary_call(
        self, label: str, root: Path, data: bytes, prompt: str, *, mode: SummaryMode | None = None,
    ) -> tuple[str, str]:
        # Rating calls omit mode. Never change the shared runner used by parallel requests.
        runner = self.runner
        if mode is not None and dataclasses.is_dataclass(runner):
            runner = dataclasses.replace(
                runner, timeout_seconds=runner.timeout_seconds * BODY_TIMEOUT_MULTIPLIER[mode],
            )
        return await self._on_terra(
            label, lambda: InputWorkspace.create(root, data, inline=True), with_data(prompt, data), runner,
        )

    async def _on_terra(
        self, label: str, workspace: Callable[[], InputWorkspace], prompt: str,
        runner: object = None,
    ) -> tuple[str, str]:
        """Return the answer and its model. Each attempt consumes a fresh workspace."""
        try:
            answer = await self._execute(label, workspace(), prompt, runner=runner, model=TERRA_MODEL)
            return answer, TERRA_MODEL
        except CodexRunError as exc:
            if exc.kind is not CodexFailure.MODEL:
                raise
        LOGGER.warning("codex_model_fallback call=%s", label)
        answer = await self._execute(label, workspace(), prompt, runner=runner)
        return answer, self.settings.codex_model

    async def rewrite_notices(self, prompt: str, data: bytes) -> str:
        """1.4.0: one batch of a server's notices in its tone; no conversation is involved."""
        root = self.settings.input_directory.absolute()
        async with self._slots:
            return await self._execute(
                "notices", InputWorkspace.create(root, data, inline=True), with_data(prompt, data),
            )

    @staticmethod
    def _compose(body: str, rating: str | None, note: str | None) -> str:
        text = body if rating is None else f"{body}\n\n{rating}"
        return strip_emoji(text) if note is not None and wants_no_emoji(note) else text

    async def _execute(
        self, label: str, workspace: InputWorkspace, prompt: str, *, runner: object = None,
        model: str | None = None,
    ) -> str:
        """One Codex run, timed under its call name (1.3.2) with its call's effort (1.3.3) and,
        for some calls, another model (1.4.4b)."""
        configured = getattr(getattr(self.runner, "contract", None), "reasoning_effort", None)
        effort = (
            "low" if label in LOW_EFFORT_CALLS else "high" if label in HIGH_EFFORT_CALLS
            else SUMMARY_EFFORT if label in GENERATION_CALLS
            else "medium" if label in MEDIUM_EFFORT_CALLS else configured
        )
        async with codex_call(label, effort), call_effort(effort), call_model(model):
            return await (runner or self.runner).execute(workspace, prompt)

    async def _ask(
        self, root: Path, data: bytes, extra: Sequence[dict], prompt: str, label: str,
        *, conversation: bool = True,
    ) -> str | None:
        """One auxiliary call over the conversation (unless left out) plus data lines; failures
        return None. 1.3.3: the data rides in the prompt (D11); the judge gets no conversation."""
        lines = b"".join(json.dumps(item, ensure_ascii=False).encode() + b"\n" for item in extra)
        payload = data.rstrip(b"\n") + b"\n" + lines if conversation else lines
        try:
            answer, _ = await self._summary_call(label, root, payload, prompt)
            return clean_model_text(answer)
        except CodexRunError:
            return None

    async def _candidates(
        self, root: Path, data: bytes, context: Sequence[dict], source_bodies: Sequence[str],
        names: Sequence[str], keys: frozenset[str], note: str | None, *, regenerate: bool,
        tone: str | None = None,
    ) -> list[str] | None:
        answer = await self._ask(
            root, data, context, rating_candidates_prompt(note, regenerate=regenerate, tone=tone),
            "candidates_retry" if regenerate else "candidates",
        )
        if answer is None:
            return None
        return filter_candidates(parse_candidates(answer), source_bodies, names, keys)

    async def _pick_rating(
        self, root: Path, data: bytes, body: str, source_bodies: Sequence[str],
        names: Sequence[str], keys: frozenset[str], note: str | None,
        recent: Sequence[str], own: str | None, tone: str | None = None,
        early: "asyncio.Task[list[str] | None] | None" = None,
    ) -> tuple[str | None, str, int, int]:
        """(rating, status, valid candidates, similar). At most three calls are added here.

        1.3.3: candidates see the conversation and recent ratings (not the summary), so they may
        already be running; the judge sees the final summary, the candidates and recent ratings.
        """
        context = _recent_lines(recent)
        found = await early if early is not None else await self._candidates(
            root, data, context, source_bodies, names, keys, note, regenerate=False, tone=tone,
        )
        fallback = (own, "fallback_summary") if own is not None else (None, "missing")
        if found is None:
            return (*fallback, 0, 0)
        similar = 0
        if found:
            answer = await self._ask(root, data, [{"type": "summary", "body": body}, *context, *(
                {"type": "candidate", "number": index, "text": item}
                for index, item in enumerate(found, start=1)
            )], rating_judge_prompt(custom_tone=tone is not None), "judge", conversation=False)
            verdict = parse_judgement(answer, len(found)) if answer is not None else None
            if verdict is None:
                return found[0], "fallback_first", len(found), 0
            marked, chosen = verdict
            similar = len(marked)
            if chosen is not None:
                return found[chosen - 1], "picked", len(found), similar
            if similar < len(found):
                remaining = [item for index, item in enumerate(found, 1) if index not in marked]
                return remaining[0], "fallback_first", len(found), similar
        again = await self._candidates(
            root, data, context, source_bodies, names, keys, note, regenerate=True, tone=tone,
        )
        if again:
            return again[0], "regenerated", len(again), similar
        return (*fallback, len(found), similar)


def _recent_lines(recent: Sequence[str]) -> list[dict]:
    return [{"type": "recent_rating", "text": item} for item in recent]


def summary_issue(
    text: str, source_bodies: Sequence[str], keys: frozenset[str] = frozenset(),
) -> OutputIssue | None:
    """Core checks on the whole answer, then a real summary must remain beside the rating."""
    issue = inspect_output(text, source_bodies, keys)
    if issue is None and summary_body_missing(split_rating(text)[0], (REFUSAL_NOTICE,)):
        return OutputIssue.NO_BODY
    return issue
