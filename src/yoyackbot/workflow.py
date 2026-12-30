"""Connect verified collection, Codex summary, and same-channel publication."""

import asyncio
import logging
import sqlite3
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

import discord
from aiohttp import ClientError

from yoyackbot import idiom, self_roast, speech_style, timing
from yoyackbot.backfill import NOT_READY_NOTICE, SQLiteBackfillStore
from yoyackbot.cache_collector import BackfillNotReady, CacheCollectionOutcome, CacheOnlyCollector
from yoyackbot.channel_config import valid_channel
from yoyackbot.codex import CodexFailure
from yoyackbot.codex_engine import CodexSummaryEngine
from yoyackbot.codex_runner import CodexRunError
from yoyackbot.collection import EMPTY_NOTICE, CollectionOutcome, CollectionUnavailable
from yoyackbot.config import Settings
from yoyackbot.cooldown import CooldownStoreError, SQLiteCooldownStore, cooldown_notice
from yoyackbot.count_collection import CountError
from yoyackbot.domain import (
    MessageRecord,
    RangeRequest,
    RequestKind,
    SummaryMode,
    SummaryRequest,
    SummaryResult,
)
from yoyackbot.errors import BUSY_NOTICE, FailureKind, message_for
from yoyackbot.history import HistoryError
from yoyackbot.idiom import IdiomFailed
from yoyackbot.input_files import ConversationTooLarge, InputFileError
from yoyackbot.job_queue import QueueClosed, QueueFull, QueueWaitExpired, SummaryJobQueue
from yoyackbot.long_range import LongRangeError
from yoyackbot.message_store import MessageStoreError, SQLiteMessageStore
from yoyackbot.notices import CATALOG
from yoyackbot.ops import (
    AuthorMetrics,
    IdiomMetrics,
    RequestMetrics,
    SelfRoastMetrics,
    StyleMetrics,
)
from yoyackbot.publisher import DiscordSummaryPublisher, PartialPublicationError
from yoyackbot.range_collection import CollectionError
from yoyackbot.rating_pool import SQLiteRecentRatings
from yoyackbot.scope import busy_notice, shortened_notice, start_notice
from yoyackbot.speed import SQLiteSpeedStore
from yoyackbot.state import ActiveJob, AdmissionKind, ChannelStates, CooldownKind
from yoyackbot.style_channel import SQLiteStyleChannelStore
from yoyackbot.style_channel_config import result_channel
from yoyackbot.summary_window import SUMMARY_RANGE_LABEL, SummaryInput
from yoyackbot.tone import SQLiteToneStore
from yoyackbot.tone_presets import find_preset
from yoyackbot.usage import USAGE_EXHAUSTED_NOTICE
from yoyackbot.watch_gate import ChannelLease
from yoyackbot.watch_store import SQLiteWatchStore, WatchStoreError

LOGGER = logging.getLogger(__name__)
FAILED_NOTICE = "⚠️ 요약을 마치지 못했소. 잠시 후 다시 시도하시오. 😵"
INVALIDATED_NOTICE = "🛑 채널 주시나 권한이 바뀌어 요약을 멈추었소. 🔒"
QUEUE_FULL_NOTICE = "🚦 요약 요청이 몰렸소. 잠시 후 다시 시도하시오. 🙏"
QUEUE_TIMEOUT_NOTICE = "⌛ 요약 대기 시간이 지났소. 다시 시도하시오. 🔁"
QUEUE_CLOSED_NOTICE = "🔌 봇이 종료 중이오. 잠시 후 다시 시도하시오. 💤"
INPUT_TOO_LARGE_NOTICE = "📚 요약할 대화가 너무 많소. 기간이나 메시지 개수를 줄여 다시 명하시오. ✂️"


class JobInvalidated(RuntimeError):
    """The watched-channel lease or Discord permission changed during a job."""


class StyleChannelError(RuntimeError):
    """Stop a report rather than publish to an unintended audience."""

    def __init__(self, reason: str) -> None:
        self.notice = CATALOG[f"style_channel.{reason}"].text
        super().__init__(reason)


def _busy_message(job: ActiveJob | None) -> str:
    if job is not None:
        if job.kind is CooldownKind.PRAISE:
            return CATALOG["praise.busy"].text
        if job.kind is CooldownKind.STYLE:
            return CATALOG["style.busy"].text
        if job.kind is CooldownKind.IDIOM:
            return idiom.BUSY_NOTICE
        if job.scope is not None:
            return busy_notice(job.scope, job.mode)
    return BUSY_NOTICE


@dataclass
class SummaryWorkflow:
    collector: CacheOnlyCollector
    engine: CodexSummaryEngine
    publisher: DiscordSummaryPublisher
    states: ChannelStates = field(default_factory=ChannelStates)
    queue: SummaryJobQueue | None = None
    readiness: Callable[[int, int], Awaitable[bool]] | None = None
    ratings: SQLiteRecentRatings | None = None
    tones: SQLiteToneStore | None = None
    speeds: SQLiteSpeedStore | None = None
    closing: bool = False
    _jobs: set[asyncio.Task] = field(default_factory=set, init=False, repr=False)
    # 1.4.2 /셀프디스: (server, person) -> monotonic time the next roast is allowed
    _roasted: dict[tuple[int, int], float] = field(default_factory=dict, init=False, repr=False)
    roast_cooldown_seconds: int = 60
    style_channels: SQLiteStyleChannelStore | None = None

    @staticmethod
    async def _channel_ready(channel: discord.TextChannel, lease: ChannelLease) -> bool:
        return await asyncio.to_thread(lease.valid) and valid_channel(channel.guild, channel.id)

    async def _summarize_guarded(
        self, messages: Sequence[MessageRecord], *, channel_name: str,
        trigger_message_id: int | None, mode: SummaryMode, request_note: str | None,
        channel: discord.TextChannel, lease: ChannelLease, metrics: RequestMetrics,
        can_continue: Callable[[], Awaitable[bool]], recent_ratings: Sequence[str] = (),
        tone: str | None = None, fast: bool = False,
    ) -> SummaryResult:
        if self.queue is not None:
            waiting_since = time.monotonic()
            try:
                slot = await self.queue.acquire(
                    guild_id=channel.guild.id, size_hint=len(messages),
                )
            finally:
                metrics.queue_ms = max(0, round((time.monotonic() - waiting_since) * 1000))
            async with slot:
                timing.mark("queued")
                return await self._run_model_guarded(
                    messages, channel_name=channel_name, trigger_message_id=trigger_message_id,
                    mode=mode, request_note=request_note, channel=channel, lease=lease,
                    metrics=metrics, can_continue=can_continue, recent_ratings=recent_ratings,
                    tone=tone, fast=fast,
                )
        return await self._run_model_guarded(
            messages, channel_name=channel_name, trigger_message_id=trigger_message_id,
            mode=mode, request_note=request_note, channel=channel, lease=lease,
            metrics=metrics, can_continue=can_continue, recent_ratings=recent_ratings,
            tone=tone, fast=fast,
        )

    async def _run_model_guarded(
        self, messages: Sequence[MessageRecord], *, channel_name: str,
        trigger_message_id: int | None, mode: SummaryMode, request_note: str | None,
        channel: discord.TextChannel, lease: ChannelLease, metrics: RequestMetrics,
        can_continue: Callable[[], Awaitable[bool]], recent_ratings: Sequence[str] = (),
        tone: str | None = None, fast: bool = False,
    ) -> SummaryResult:
        if not await can_continue():
            raise JobInvalidated
        model_started = time.monotonic()
        model = asyncio.create_task(self.engine.summarize(
            messages, channel_name=channel_name, range_label=SUMMARY_RANGE_LABEL,
            trigger_message_id=trigger_message_id, mode=mode, request_note=request_note,
            on_input_size=lambda size: setattr(metrics, "input_bytes", size),
            recent_ratings=tuple(recent_ratings), tone=tone, fast=fast,
        ))
        try:
            while True:
                done, _ = await asyncio.wait({model}, timeout=0.5)
                if done:
                    return await model
                if not await can_continue():
                    raise JobInvalidated
        finally:
            metrics.model_ms = max(0, round((time.monotonic() - model_started) * 1000))
            if not model.done():
                model.cancel()
                await asyncio.gather(model, return_exceptions=True)

    async def _recent_ratings(self, guild_id: int, channel_id: int) -> tuple[str, ...]:
        """The channel's last posted ratings; an unreadable store just means none."""
        if self.ratings is None:
            return ()
        try:
            return tuple(await asyncio.to_thread(self.ratings.recent, guild_id, channel_id))
        except sqlite3.Error:
            LOGGER.warning("recent_rating_read_failed")
            return ()

    async def run_idiom(
        self, guild_id: int, channel: discord.TextChannel, lease: ChannelLease,
        send_notice: Callable[[str], Awaitable[None]], *, accepted_at: datetime,
        trigger_message_id: int | None, surface: str = "text",
    ) -> str:
        """`!!말하자면` and `/말하자면` (1.3.4): the summaries' channel slot, queue and readiness;
        its own cooldown (1.3.1). Returns the metrics outcome, e.g. "success"."""
        metrics = IdiomMetrics(surface=surface)
        timeline = timing.claim()
        task = asyncio.current_task()
        if task is not None:
            self._jobs.add(task)
        try:
            if self.closing:
                metrics.outcome = "queue_closed"
                await send_notice(idiom.QUEUE_NOTICE)
            else:
                await self._run_idiom(
                    guild_id, channel, lease, send_notice, metrics,
                    accepted_at=accepted_at, trigger_message_id=trigger_message_id,
                )
        except asyncio.CancelledError:
            metrics.outcome = "cancelled"
            raise
        finally:
            metrics.emit()
            timeline.emit("idiom", metrics.request_id, metrics.outcome)
            if task is not None:
                self._jobs.discard(task)
        return metrics.outcome

    async def _run_idiom(
        self, guild_id: int, channel: discord.TextChannel, lease: ChannelLease,
        send_notice: Callable[[str], Awaitable[None]], metrics: IdiomMetrics, *,
        accepted_at: datetime, trigger_message_id: int | None,
    ) -> None:
        channel_id = channel.id
        if (
            getattr(channel, "type", None) is not discord.ChannelType.text
            or getattr(getattr(channel, "guild", None), "id", None) != guild_id
            or not await self._channel_ready(channel, lease)
        ):
            metrics.outcome = "channel_unavailable"
            await send_notice(idiom.INVALIDATED_NOTICE)
            return
        if self.collector.max_count < idiom.RECENT_MESSAGES:
            metrics.outcome = "limit"
            await send_notice(idiom.LIMIT_NOTICE)
            return
        admission = await self.states.admit(guild_id, channel_id, kind=CooldownKind.IDIOM)
        if admission.kind is AdmissionKind.BUSY:
            metrics.outcome = "busy"
            await send_notice(idiom.BUSY_NOTICE)
            return
        if admission.kind is AdmissionKind.COOLDOWN:
            metrics.outcome = "cooldown"
            await send_notice(idiom.cooldown_notice(admission.remaining_seconds))
            return
        timing.mark("admitted")
        completed = False
        outcome: CollectionOutcome | None = None

        async def can_continue() -> bool:
            if not await self._channel_ready(channel, lease):
                return False
            if self.readiness is not None and not await self.readiness(guild_id, channel_id):
                raise BackfillNotReady("Cache or Gateway is no longer ready")
            if isinstance(outcome, CacheCollectionOutcome):
                await self.collector.validate_selection(
                    guild_id, channel_id, outcome.cache_generation, outcome.messages,
                )
            return True

        try:
            if self.readiness is not None and not await self.readiness(guild_id, channel_id):
                metrics.outcome = "not_ready"
                await send_notice(idiom.NOT_READY_NOTICE)
                return
            # No start notice (1.3.1): the answer line is the only post on success.
            if admission.job is not None:
                admission.job.announced.set()
            outcome = await self.collector.collect(
                channel, guild_id=guild_id, channel_id=channel_id,
                request=RangeRequest(
                    RequestKind.COUNT, accepted_at, count=idiom.RECENT_MESSAGES,
                    trigger_message_id=trigger_message_id,
                ),
                can_continue=can_continue,
            )
            timing.mark("collected")
            metrics.selected_count = len(outcome.messages)
            if not outcome.messages:
                metrics.outcome = "empty"
                await send_notice(idiom.EMPTY_NOTICE)
                return
            if not await can_continue():
                raise JobInvalidated
            fast = await self._fast(guild_id, metrics)
            result = await self._guarded_model(
                lambda: self.engine.idiom(
                    outcome.messages, channel_name=channel.name,
                    trigger_message_id=trigger_message_id, fast=fast,
                ),
                guild_id=guild_id, size=len(outcome.messages), metrics=metrics,
                can_continue=can_continue,
            )
            metrics.calls, metrics.idioms, metrics.words = result.calls, result.idioms, result.words
            metrics.selected_kind = result.selected_kind
            if not await can_continue():
                raise JobInvalidated
            try:
                await channel.send(result.text, allowed_mentions=discord.AllowedMentions.none())
            except (discord.DiscordException, OSError):
                metrics.outcome = "post_error"
                return
            timing.mark("posted")
            await self.states.finish_success(
                guild_id, channel_id, self.collector.clock(), CooldownKind.IDIOM,
            )
            metrics.outcome = "success"
            completed = True
        except JobInvalidated:
            metrics.outcome = "invalidated"
            await send_notice(idiom.INVALIDATED_NOTICE)
        except BackfillNotReady as exc:
            metrics.outcome = "not_ready"
            await send_notice(exc.idiom_notice or idiom.NOT_READY_NOTICE)
        except (CollectionError, CollectionUnavailable, HistoryError, CountError, LongRangeError,
                MessageStoreError, WatchStoreError):
            metrics.outcome = "history_error"
            await send_notice(idiom.FAILED_NOTICE)
        except ConversationTooLarge:
            metrics.outcome = "input_error"
            await send_notice(idiom.TOO_LARGE_NOTICE)
        except IdiomFailed:
            metrics.outcome = "no_choice"
            await send_notice(idiom.FAILED_NOTICE)
        except (CodexRunError, InputFileError):
            metrics.outcome = "model_error"
            await send_notice(idiom.FAILED_NOTICE)
        except (QueueFull, QueueWaitExpired, QueueClosed) as exc:
            metrics.outcome = {QueueFull: "queue_full", QueueWaitExpired: "queue_timeout",
                               QueueClosed: "queue_closed"}[type(exc)]
            await send_notice(idiom.QUEUE_NOTICE)
        except Exception:  # noqa: BLE001
            metrics.outcome = "unexpected"
            LOGGER.warning("idiom_job_failed")
            await send_notice(idiom.FAILED_NOTICE)
        finally:
            if not completed:
                await self.states.finish(guild_id, channel_id)

    async def run_praise(
        self, channel: discord.TextChannel, lease: ChannelLease, target_id: int,
        send_notice: Callable[[str], Awaitable[None]], *, requested_at: datetime,
    ) -> None:
        """Praise one live message. A strict reply prevents an orphan post on deletion."""
        guild_id, channel_id = lease.guild_id, lease.channel_id
        metrics = AuthorMetrics()
        timeline = timing.claim()
        task = asyncio.current_task()
        if task is not None:
            self._jobs.add(task)
        admitted = False

        async def allowed() -> bool:
            return (
                channel.type is discord.ChannelType.text and channel.id == channel_id
                and channel.guild.id == guild_id and await self._channel_ready(channel, lease)
            )

        async def original() -> tuple[str, datetime | None]:
            message = await channel.fetch_message(target_id)
            if (
                message.id != target_id or message.channel.id != channel_id
                or message.guild is None or message.guild.id != guild_id
                or (message.edited_at is not None and message.edited_at > requested_at)
                or not await allowed()
            ):
                raise JobInvalidated
            return message.content, message.edited_at

        async def generate() -> tuple[tuple[str, datetime | None], str] | None:
            # Read only once the queue grants a slot. Cached text may predate a deletion.
            fast = await self._fast(guild_id, metrics)
            tone = await self._author_tone(guild_id, metrics)
            snapshot = await original()
            content, _ = snapshot
            if not content.strip():
                return None
            timing.mark("collected")
            return snapshot, await self.engine.praise(content, tone=tone, fast=fast)

        try:
            if self.closing:
                raise QueueClosed
            admission = await self.states.admit(guild_id, channel_id, kind=CooldownKind.PRAISE)
            if admission.kind is not AdmissionKind.ACCEPTED:
                metrics.outcome = "busy"
                await send_notice(_busy_message(admission.job))
                return
            admitted = True
            timing.mark("admitted")
            if admission.job is not None:
                admission.job.announced.set()
            result = await self._guarded_model(
                generate, guild_id=guild_id, size=1, metrics=metrics, can_continue=allowed,
            )
            if result is None:
                metrics.outcome = "empty"
                await send_notice(CATALOG["praise.empty"].text)
                return
            snapshot, text = result
            if not await allowed() or await original() != snapshot:
                raise JobInvalidated
            await channel.send(
                text, reference=discord.MessageReference(
                    guild_id=guild_id, channel_id=channel_id, message_id=target_id,
                    fail_if_not_exists=True,
                ),
                allowed_mentions=discord.AllowedMentions.none(), mention_author=False,
                suppress_embeds=True,
            )
            timing.mark("posted")
            metrics.outcome = "success"
        except (JobInvalidated, discord.DiscordException, ClientError, OSError):
            metrics.outcome = "unavailable"
            await send_notice(CATALOG["praise.unavailable"].text)
        except (QueueClosed, QueueFull, QueueWaitExpired):
            metrics.outcome = "queue_error"
            await send_notice(CATALOG["praise.failed"].text)
        except (CodexRunError, InputFileError):
            metrics.outcome = "model_error"
            await send_notice(CATALOG["praise.failed"].text)
        except asyncio.CancelledError:
            metrics.outcome = "cancelled"
            raise
        except Exception:  # noqa: BLE001
            metrics.outcome = "unexpected"
            LOGGER.warning("praise_job_failed")
            await send_notice(CATALOG["praise.failed"].text)
        finally:
            if admitted:
                await self.states.finish(guild_id, channel_id)
            timeline.emit("praise", metrics.request_id, metrics.outcome)
            if task is not None:
                self._jobs.discard(task)

    async def run_style(
        self, channel: discord.TextChannel, lease: ChannelLease,
        send_notice: Callable[[str], Awaitable[None]], *, target: discord.Member,
        accepted_at: datetime, requester: discord.Member | discord.User | None = None,
    ) -> str:
        """Reserve the same channel slot as summaries, with a separate success cooldown."""
        metrics = StyleMetrics()
        timeline = timing.claim()
        task = asyncio.current_task()
        if task is not None:
            self._jobs.add(task)
        guild_id, channel_id = lease.guild_id, lease.channel_id
        admitted = False
        failed = CATALOG["style.failed"].text
        try:
            if self.closing:
                raise QueueClosed
            if (
                getattr(channel, "type", None) is not discord.ChannelType.text
                or channel.id != channel_id or channel.guild.id != guild_id
                or not await self._channel_ready(channel, lease)
            ):
                raise JobInvalidated
            if target.bot or getattr(getattr(target, "guild", None), "id", None) != guild_id:
                metrics.outcome = "target"
                await send_notice(CATALOG["style.target"].text)
                return metrics.outcome
            admission = await self.states.admit(guild_id, channel_id, kind=CooldownKind.STYLE)
            if admission.kind is AdmissionKind.BUSY:
                metrics.outcome = "busy"
                await send_notice(_busy_message(admission.job))
                return metrics.outcome
            if admission.kind is AdmissionKind.COOLDOWN:
                metrics.outcome = "cooldown"
                await send_notice(CATALOG["style.cooldown"].text.format(
                    seconds=admission.remaining_seconds,
                ))
                return metrics.outcome
            admitted = True
            timing.mark("admitted")
            # Analysis has no public start notice. Concurrent summaries can reply now.
            if admission.job is not None:
                admission.job.announced.set()
            result = await self._analyze_style(channel, lease, target, accepted_at, metrics, requester)
            if result is None:
                metrics.outcome = "empty"
                await send_notice(CATALOG["style.empty"].text)
                return metrics.outcome
            report, destination = result
            try:
                posted = await destination.send(
                    report.text, allowed_mentions=discord.AllowedMentions.none(),
                )
            except (discord.DiscordException, ClientError, OSError):
                metrics.outcome = "post_error"
                await send_notice(failed)
                return metrics.outcome
            timing.mark("posted")
            metrics.outcome = "success"
            try:
                await self.states.finish_success(
                    guild_id, channel_id, self.collector.clock(), CooldownKind.STYLE,
                )
                admitted = False
            except CooldownStoreError:
                # The channel already received the report. Do not announce a failure.
                LOGGER.warning("style_cooldown_write_failed")
            if destination.id != channel_id:
                # Only the preview can ping the selected member, never the full report or fallback.
                try:
                    await channel.send(
                        report.preview(guild_id, target.id, posted.jump_url),
                        allowed_mentions=discord.AllowedMentions(
                            users=[target], roles=False, everyone=False, replied_user=False,
                        ),
                        suppress_embeds=True,
                    )
                except (discord.DiscordException, ClientError, OSError):
                    LOGGER.warning("style_result_link_failed")
                    await send_notice(
                        CATALOG["style_channel.link_failed"].text + f"\n<{posted.jump_url}>",
                    )
        except StyleChannelError as exc:
            metrics.outcome = "invalidated"
            await send_notice(exc.notice)
        except JobInvalidated:
            metrics.outcome = "invalidated"
            await send_notice(CATALOG["style.invalidated"].text)
        except BackfillNotReady as exc:
            metrics.outcome = "not_ready"
            await send_notice(exc.notice or NOT_READY_NOTICE)
        except (CollectionUnavailable, MessageStoreError, LongRangeError, CooldownStoreError):
            metrics.outcome = "history_error"
            await send_notice(failed)
        except (CodexRunError, InputFileError, ValueError):
            metrics.outcome = "model_error"
            await send_notice(failed)
        except (QueueFull, QueueWaitExpired, QueueClosed) as exc:
            metrics.outcome = {QueueFull: "queue_full", QueueWaitExpired: "queue_timeout",
                               QueueClosed: "queue_closed"}[type(exc)]
            await send_notice(QUEUE_CLOSED_NOTICE if self.closing else QUEUE_FULL_NOTICE)
        except asyncio.CancelledError:
            metrics.outcome = "cancelled"
            raise
        except Exception:  # noqa: BLE001
            metrics.outcome = "unexpected"
            LOGGER.warning("style_job_failed")
            await send_notice(failed)
        finally:
            if admitted:
                await self.states.finish(guild_id, channel_id)
            metrics.emit()
            timeline.emit("style", metrics.request_id, metrics.outcome)
            if task is not None:
                self._jobs.discard(task)
        return metrics.outcome

    async def _style_channel_id(self, guild_id: int) -> int | None:
        if self.style_channels is None:
            return None
        try:
            return await asyncio.to_thread(self.style_channels.get, guild_id)
        except sqlite3.Error as exc:
            LOGGER.warning("style_channel_read_failed")
            raise StyleChannelError("failed") from exc

    async def _analyze_style(
        self, channel: discord.TextChannel, lease: ChannelLease, target: discord.Member,
        accepted_at: datetime, metrics: StyleMetrics, requester: discord.Member | discord.User | None,
    ) -> tuple[speech_style.StyleReport, discord.TextChannel] | None:
        guild_id, channel_id = lease.guild_id, lease.channel_id
        configured = await self._style_channel_id(guild_id)
        redirected = configured is not None and configured != channel_id
        if self.readiness is not None and not await self.readiness(guild_id, channel_id):
            raise BackfillNotReady("Cache or Gateway is not ready")
        generation = await self.collector.generation(guild_id, channel_id)
        if generation is None:
            raise BackfillNotReady("Cache is not ready")
        messages = tuple(await asyncio.to_thread(
            self.collector.messages.by_author, guild_id, channel_id, target.id,
            self.collector.cutoff(), accepted_at, speech_style.RECENT_LIMIT,
        ))
        metrics.messages = len(messages)
        timing.mark("collected")

        async def can_continue() -> bool:
            if not await self._channel_ready(channel, lease):
                return False
            if self.readiness is not None and not await self.readiness(guild_id, channel_id):
                raise BackfillNotReady("Cache or Gateway is no longer ready")
            await self.collector.validate_selection(guild_id, channel_id, generation, messages)
            if await self._style_channel_id(guild_id) != configured:
                raise StyleChannelError("changed")
            if redirected and result_channel(channel.guild, configured, requester) is None:
                raise StyleChannelError("unavailable")
            return True

        if not await can_continue():
            raise JobInvalidated
        if not messages:
            return None
        fast = await self._fast(guild_id, metrics)
        tone = await self._author_tone(guild_id, metrics)
        report = await self._guarded_model(
            lambda: self.engine.analyze_style(
                messages, tone=tone, display_name=target.display_name, fast=fast,
            ),
            guild_id=guild_id, size=len(messages), metrics=metrics, can_continue=can_continue,
        )
        if redirected:
            # This client disables the member cache. Recheck the caller's roles after the model.
            assert requester is not None
            try:
                requester = await channel.guild.fetch_member(requester.id)
            except (discord.DiscordException, ClientError, OSError) as exc:
                raise StyleChannelError("unavailable") from exc
        if not await can_continue():
            raise JobInvalidated
        destination = result_channel(channel.guild, configured, requester) if redirected else channel
        if destination is None:
            raise StyleChannelError("unavailable")
        return report, destination

    async def run_self_roast(
        self, guild_id: int, channel: discord.TextChannel, user_id: int, lease: ChannelLease,
        send_notice: Callable[[str], Awaitable[None]], *, accepted_at: datetime,
    ) -> str:
        """1.4.2 `/셀프디스`: the caller's own recent words here → one jab, posted plainly.
        Shares the model queue (not the channel slot); returns the metrics outcome."""
        metrics = SelfRoastMetrics()
        task = asyncio.current_task()
        if task is not None:
            self._jobs.add(task)
        try:
            if self.closing:
                metrics.outcome = "queue_closed"
                await send_notice(self_roast.QUEUE)
            else:
                await self._run_self_roast(
                    guild_id, channel, user_id, lease, send_notice, metrics, accepted_at=accepted_at,
                )
        except asyncio.CancelledError:
            metrics.outcome = "cancelled"
            raise
        finally:
            metrics.emit()
            if task is not None:
                self._jobs.discard(task)
        return metrics.outcome

    async def _run_self_roast(
        self, guild_id: int, channel: discord.TextChannel, user_id: int, lease: ChannelLease,
        send_notice: Callable[[str], Awaitable[None]], metrics: SelfRoastMetrics, *,
        accepted_at: datetime,
    ) -> None:
        channel_id = channel.id
        if (
            getattr(channel, "type", None) is not discord.ChannelType.text
            or getattr(getattr(channel, "guild", None), "id", None) != guild_id
            or not await self._channel_ready(channel, lease)
        ):
            metrics.outcome = "channel_unavailable"
            await send_notice(idiom.INVALIDATED_NOTICE)
            return
        now = time.monotonic()
        key = (guild_id, user_id)
        if self._roasted.get(key, 0) > now:
            metrics.outcome = "cooldown"
            await send_notice(self_roast.COOLDOWN.format(seconds=max(1, round(self._roasted[key] - now))))
            return
        self._roasted = {k: until for k, until in self._roasted.items() if until > now}
        self._roasted[key] = now + self.roast_cooldown_seconds  # held while it runs, too

        async def can_continue() -> bool:
            if not await self._channel_ready(channel, lease):
                return False
            if self.readiness is not None and not await self.readiness(guild_id, channel_id):
                raise BackfillNotReady("Cache or Gateway is no longer ready")
            await self.collector.validate_selection(guild_id, channel_id, generation, messages)
            return True

        posted = False
        try:
            if self.readiness is not None and not await self.readiness(guild_id, channel_id):
                metrics.outcome = "not_ready"
                await send_notice(self_roast.NOT_READY)
                return
            generation = await self.collector.generation(guild_id, channel_id)
            if generation is None:
                raise BackfillNotReady("Cache is no longer ready")
            messages = tuple(await asyncio.to_thread(
                self.collector.messages.by_author, guild_id, channel_id, user_id,
                accepted_at - timedelta(days=self_roast.RECENT_DAYS), accepted_at,
                self_roast.RECENT_LIMIT,
            ))
            metrics.messages = len(messages)
            await self.collector.validate_selection(guild_id, channel_id, generation, messages)
            if len(messages) < self_roast.MIN_MESSAGES:
                metrics.outcome = "too_few"
                await send_notice(self_roast.TOO_FEW)
                return
            fast = await self._fast(guild_id, metrics)
            tone = await self._author_tone(guild_id, metrics)
            text = None
            for retry in (False, True):
                metrics.calls += 1
                answer = await self._guarded_model(
                    lambda retry=retry: self.engine.self_roast(
                        messages, self_roast.self_roast_prompt(tone, retry=retry),
                        channel_name=channel.name, retry=retry, fast=fast,
                    ),
                    guild_id=guild_id, size=len(messages), metrics=metrics,
                    can_continue=can_continue,
                )
                candidate = self_roast.clean_answer(answer)
                reason = self_roast.problem(candidate)
                if reason is None:
                    text = candidate
                    break
                metrics.rejected = reason
            if text is None:
                metrics.outcome = "rejected"
                await send_notice(self_roast.FAILED)
                return
            if not await can_continue():
                raise JobInvalidated
            try:
                await channel.send(
                    self_roast.post_text(user_id, text),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except (discord.DiscordException, OSError):
                metrics.outcome = "post_error"
                return
            posted = True
            metrics.outcome = "success"
        except JobInvalidated:
            metrics.outcome = "invalidated"
            await send_notice(idiom.INVALIDATED_NOTICE)
        except BackfillNotReady as exc:
            metrics.outcome = "not_ready"
            await send_notice(exc.notice or self_roast.NOT_READY)
        except (CollectionUnavailable, MessageStoreError, ConversationTooLarge, LongRangeError):
            metrics.outcome = "history_error"
            await send_notice(self_roast.FAILED)
        except (CodexRunError, InputFileError):
            metrics.outcome = "model_error"
            await send_notice(self_roast.FAILED)
        except (QueueFull, QueueWaitExpired, QueueClosed) as exc:
            metrics.outcome = {QueueFull: "queue_full", QueueWaitExpired: "queue_timeout",
                               QueueClosed: "queue_closed"}[type(exc)]
            await send_notice(self_roast.QUEUE)
        except Exception:  # noqa: BLE001
            metrics.outcome = "unexpected"
            LOGGER.warning("self_roast_job_failed")
            await send_notice(self_roast.FAILED)
        finally:
            if not posted:
                self._roasted.pop(key, None)  # only a posted jab starts the cooldown

    async def _author_tone(self, guild_id: int, metrics: AuthorMetrics) -> str | None:
        tone = None
        if self.tones is not None:
            try:
                tone = await asyncio.to_thread(self.tones.get, guild_id)
            except sqlite3.Error:
                LOGGER.warning("tone_read_failed")
        metrics.tone = "default" if tone is None else "preset" if find_preset(tone) else "custom"
        return tone

    async def _guarded_model[T](
        self, call: Callable[[], Awaitable[T]], *, guild_id: int, size: int,
        metrics: IdiomMetrics | AuthorMetrics, can_continue: Callable[[], Awaitable[bool]],
    ) -> T:
        """The shared queue slot, then the model call cancelled if the channel stops being valid."""
        async def guarded() -> T:
            if not await can_continue():
                raise JobInvalidated
            started = time.monotonic()
            task = asyncio.create_task(call())
            try:
                while True:
                    done, _ = await asyncio.wait({task}, timeout=0.5)
                    if done:
                        return await task
                    if not await can_continue():
                        raise JobInvalidated
            finally:
                metrics.model_ms = max(0, round((time.monotonic() - started) * 1000))
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

        if self.queue is None:
            return await guarded()
        slot = await self.queue.acquire(guild_id=guild_id, size_hint=size)
        async with slot:
            timing.mark("queued")
            return await guarded()

    async def _fast(
        self, guild_id: int, metrics: RequestMetrics | IdiomMetrics | AuthorMetrics,
    ) -> bool:
        """`/속도 설정` for this server; an unreadable store means the standard tier."""
        fast = False
        if self.speeds is not None:
            try:
                fast = await asyncio.to_thread(self.speeds.fast, guild_id)
            except sqlite3.Error:
                LOGGER.warning("speed_read_failed")
        metrics.speed = "fast" if fast else "standard"
        return fast

    async def _tone(self, guild_id: int, metrics: RequestMetrics) -> str | None:
        """This server's tone; an unreadable store falls back to the default tone."""
        tone = None
        if self.tones is not None:
            try:
                tone = await asyncio.to_thread(self.tones.get, guild_id)
            except sqlite3.Error:
                LOGGER.warning("tone_read_failed")
        metrics.tone = "default" if tone is None else "custom"
        return tone

    async def shutdown(self) -> None:
        self.closing = True
        active = [task for task in self._jobs if task is not asyncio.current_task()]
        for task in active:
            task.cancel()
        if self.queue is not None:
            await self.queue.close()
        await asyncio.gather(*active, return_exceptions=True)

    async def run(
        self, request: SummaryRequest, channel: discord.TextChannel,
        lease: ChannelLease, send_notice: Callable[[str], Awaitable[None]],
    ) -> None:
        metrics = RequestMetrics(request.requested_range.kind.value, mode=request.mode.value)
        timeline = timing.claim()
        task = asyncio.current_task()
        if task is not None:
            self._jobs.add(task)
        try:
            if self.closing:
                metrics.outcome = "queue_closed"
                metrics.error_kind = "queue"
                metrics.failure_detail = "queue_closed"
                await send_notice(QUEUE_CLOSED_NOTICE)
                return
            await self._run(request, channel, lease, send_notice, metrics)
        except asyncio.CancelledError:
            metrics.outcome = "cancelled"
            metrics.model_result = (
                "cancelled" if metrics.model_result == "running" else metrics.model_result
            )
            raise
        finally:
            metrics.emit()
            timeline.emit("summary", metrics.request_id, metrics.outcome)
            if task is not None:
                self._jobs.discard(task)

    async def _run(
        self, request: SummaryRequest, channel: discord.TextChannel,
        lease: ChannelLease, send_notice: Callable[[str], Awaitable[None]],
        metrics: RequestMetrics,
    ) -> None:
        guild_id, channel_id = request.guild_id, request.channel_id
        if (
            getattr(channel, "type", None) is not discord.ChannelType.text
            or getattr(channel, "id", None) != channel_id
            or getattr(getattr(channel, "guild", None), "id", None) != guild_id
            or not await self._channel_ready(channel, lease)
        ):
            metrics.outcome = "channel_unavailable"
            metrics.error_kind = "permission"
            metrics.failure_detail = "permission"
            await send_notice(FAILED_NOTICE)
            return
        while True:
            admission = await self.states.admit(
                guild_id, channel_id, scope=request.scope, mode=request.mode,
            )
            if admission.kind is not AdmissionKind.BUSY:
                break
            job = admission.job
            if job is not None and not job.announced.is_set():
                # Never overtake the running request's start notice; if it ended without
                # announcing (not ready or send failure), judge this request afresh.
                await job.announced.wait()
                if await self.states.active(guild_id, channel_id) is not job:
                    continue
            metrics.outcome = "busy"
            await send_notice(_busy_message(job))
            return
        if admission.kind is AdmissionKind.COOLDOWN:
            metrics.outcome = "cooldown"
            await send_notice(cooldown_notice(admission.remaining_seconds))
            return
        timing.mark("admitted")
        completed = False
        try:
            if self.readiness is not None and not await self.readiness(guild_id, channel_id):
                metrics.outcome = "not_ready"
                await send_notice(NOT_READY_NOTICE)
                return
            if request.scope is not None:
                try:
                    await send_notice(start_notice(request.scope, request.mode))
                except (discord.DiscordException, OSError):
                    metrics.outcome = "notice_error"
                    metrics.error_kind = "send"
                    metrics.failure_detail = "send"
                    LOGGER.warning("summary_start_notice_failed")
                    return
                timing.mark("start_notice")
            if admission.job is not None:
                admission.job.announced.set()

            outcome: CollectionOutcome | None = None

            async def can_continue() -> bool:
                if not await self._channel_ready(channel, lease):
                    return False
                if self.readiness is not None and not await self.readiness(guild_id, channel_id):
                    raise BackfillNotReady("Cache or Gateway is no longer ready")
                if isinstance(outcome, CacheCollectionOutcome):
                    await self.collector.validate_selection(
                        guild_id, channel_id, outcome.cache_generation, outcome.messages,
                    )
                return True

            collecting_since = time.monotonic()
            summary_input = SummaryInput(channel.name, request.request_note)
            try:
                outcome = await self.collector.collect(
                    channel, guild_id=guild_id, channel_id=channel_id,
                    request=request.requested_range,
                    can_continue=can_continue,
                    summary_input=summary_input,
                )
            finally:
                metrics.collection_ms = max(
                    0, round((time.monotonic() - collecting_since) * 1000)
                )
            timing.mark("collected")
            metrics.selected_count = len(outcome.messages)
            metrics.cache_count = outcome.cache_count
            metrics.history_count = outcome.history_count
            metrics.history_pages = outcome.pages
            metrics.cache_fallback = outcome.fallback_used
            if outcome.empty:
                metrics.outcome = "empty"
                await send_notice(EMPTY_NOTICE)
                return
            if not await can_continue():
                raise JobInvalidated
            if isinstance(outcome, CacheCollectionOutcome) and outcome.shortened is not None:
                reduced = outcome.shortened
                request = replace(request, requested_range=reduced.request, scope=reduced.scope)
                try:
                    await send_notice(shortened_notice(reduced.scope, request.mode))
                except (discord.DiscordException, OSError):
                    metrics.outcome = "notice_error"
                    metrics.error_kind = "send"
                    metrics.failure_detail = "send"
                    LOGGER.warning("summary_shortened_notice_failed")
                    return
                if admission.job is not None:
                    admission.job.scope = reduced.scope
                if not await can_continue():
                    raise JobInvalidated
            metrics.model_result = "running"
            model_messages = outcome.messages
            if isinstance(outcome, CacheCollectionOutcome) and outcome.summary_messages is not None:
                model_messages = outcome.summary_messages
            result = await self._summarize_guarded(
                model_messages, channel_name=summary_input.channel_name,
                trigger_message_id=request.requested_range.trigger_message_id,
                mode=request.mode, request_note=request.request_note, channel=channel,
                lease=lease, metrics=metrics, can_continue=can_continue,
                recent_ratings=await self._recent_ratings(guild_id, channel_id),
                tone=await self._tone(guild_id, metrics), fast=await self._fast(guild_id, metrics),
            )
            metrics.model_result = "success"
            metrics.rating = result.rating
            metrics.rating_candidates = result.rating_candidates
            metrics.rating_similar = result.rating_similar
            metrics.ongoing_jab = result.ongoing_jab
            metrics.topic_critique = result.topic_critique
            metrics.name_underline = result.name_underline
            if not await can_continue():
                raise JobInvalidated
            if isinstance(self.publisher, DiscordSummaryPublisher):
                receipt = await self.publisher.publish(
                    request, result, outcome.messages, can_continue=can_continue,
                )
            else:
                receipt = await self.publisher.publish(request, result, outcome.messages)
            metrics.post_result = "success"
            timing.mark("posted")
            await self.states.finish_success(guild_id, channel_id, receipt.last_success_at)
            if result.rating_text is not None and self.ratings is not None:
                try:
                    await asyncio.to_thread(
                        self.ratings.add, guild_id, channel_id, result.rating_text,
                        posted_at=receipt.last_success_at,
                    )
                except sqlite3.Error:
                    LOGGER.warning("recent_rating_save_failed")
            metrics.outcome = "success"
            completed = True
        except JobInvalidated:
            metrics.outcome = "invalidated"
            metrics.error_kind = "permission"
            metrics.failure_detail = "permission"
            if metrics.model_result == "running":
                metrics.model_result = "cancelled"
            await send_notice(INVALIDATED_NOTICE)
        except BackfillNotReady as exc:
            metrics.outcome = "not_ready"
            if metrics.model_result == "running":
                metrics.model_result = "cancelled"
            await send_notice(exc.notice or NOT_READY_NOTICE)
        except (CollectionError, CollectionUnavailable, HistoryError, CountError, LongRangeError,
                MessageStoreError, WatchStoreError):
            metrics.outcome = "history_error"
            metrics.error_kind = "history"
            metrics.failure_detail = "history"
            await send_notice(message_for(FailureKind.HISTORY))
        except ConversationTooLarge:
            metrics.outcome = "input_error"
            metrics.model_result = "not_started"
            metrics.error_kind = "input"
            metrics.failure_detail = "input_size"
            await send_notice(INPUT_TOO_LARGE_NOTICE)
        except InputFileError:
            metrics.outcome = "input_error"
            metrics.model_result = "not_started"
            metrics.error_kind = "input"
            metrics.failure_detail = "input_file"
            await send_notice(message_for(FailureKind.MODEL))
        except CodexRunError as exc:
            metrics.outcome = "model_error"
            metrics.model_result = "failure"
            metrics.error_kind = "model"
            metrics.failure_detail = exc.kind.value
            await send_notice(
                USAGE_EXHAUSTED_NOTICE if exc.kind is CodexFailure.USAGE_LIMIT
                else message_for(FailureKind.MODEL)
            )
        except PartialPublicationError as exc:
            metrics.outcome = "post_error"
            metrics.post_result = "partial"
            metrics.error_kind = "send"
            metrics.failure_detail = "send"
            cause = exc.__cause__
            if isinstance(cause, BackfillNotReady) and cause.notice:
                await send_notice(cause.notice)
            else:
                await send_notice(message_for(FailureKind.SEND))
        except QueueFull:
            metrics.outcome = "queue_full"
            metrics.error_kind = "queue"
            metrics.failure_detail = "queue_full"
            metrics.model_result = "not_started"
            await send_notice(QUEUE_FULL_NOTICE)
        except QueueWaitExpired:
            metrics.outcome = "queue_timeout"
            metrics.error_kind = "queue"
            metrics.failure_detail = "queue_timeout"
            metrics.model_result = "not_started"
            await send_notice(QUEUE_TIMEOUT_NOTICE)
        except QueueClosed:
            metrics.outcome = "queue_closed"
            metrics.error_kind = "queue"
            metrics.failure_detail = "queue_closed"
            metrics.model_result = "not_started"
            await send_notice(QUEUE_CLOSED_NOTICE)
        except Exception:  # noqa: BLE001
            metrics.outcome = "unexpected"
            metrics.error_kind = "unexpected"
            metrics.failure_detail = "unexpected"
            LOGGER.warning("summary_job_failed")
            await send_notice(FAILED_NOTICE)
        finally:
            if not completed:
                await self.states.finish(guild_id, channel_id)


def build_workflow(
    settings: Settings, client: discord.Client,
    watches: SQLiteWatchStore, messages: SQLiteMessageStore,
) -> SummaryWorkflow:
    clock = getattr(client, "clock", None)
    collector = CacheOnlyCollector(
        watches, messages, SQLiteBackfillStore(
            settings.database_path, retention_days=settings.cache_retention_days, clock=clock,
        ),
        retention_days=settings.cache_retention_days, max_days=settings.max_days,
        max_count=settings.max_messages, max_content_bytes=settings.max_input_bytes,
        clock=clock,
    )

    async def ready(guild_id: int, channel_id: int) -> bool:
        if not getattr(client, "cache_available", lambda: True)():
            return False
        return await collector.ready(guild_id, channel_id)

    return SummaryWorkflow(
        collector, CodexSummaryEngine.from_settings(settings),
        DiscordSummaryPublisher(client, watches, settings, clock=collector.clock),
        ChannelStates(SQLiteCooldownStore(
            settings.database_path, duration_seconds=settings.success_cooldown_seconds
        ), idiom_cooldowns=SQLiteCooldownStore(
            settings.database_path, duration_seconds=settings.success_cooldown_seconds,
            table="idiom_cooldowns",
        ), style_cooldowns=SQLiteCooldownStore(
            settings.database_path, duration_seconds=settings.success_cooldown_seconds,
            table="style_cooldowns",
        ), clock=collector.clock),
        SummaryJobQueue(
            concurrency=settings.codex_concurrency, capacity=settings.queue_capacity,
            wait_seconds=settings.queue_wait_seconds,
        ),
        readiness=ready,
        ratings=SQLiteRecentRatings(
            settings.database_path, retention_days=settings.cache_retention_days, clock=clock,
        ),
        tones=SQLiteToneStore(settings.database_path),
        speeds=SQLiteSpeedStore(settings.database_path),
        style_channels=SQLiteStyleChannelStore(settings.database_path),
    )
