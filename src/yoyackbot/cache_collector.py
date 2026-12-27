"""Serve ordinary summaries from the completed channel cache without Discord History."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import discord

from yoyackbot.backfill import BackfillError, SQLiteBackfillStore, summary_ready
from yoyackbot.collection import CollectionOutcome, CollectionUnavailable
from yoyackbot.count_collection import CountError, CountFailure
from yoyackbot.domain import MessageRecord, RangeRequest, RequestKind
from yoyackbot.input_files import MIN_MESSAGE_LINE_BYTES, ConversationTooLarge
from yoyackbot.long_range import LongRangeError, LongRangeFailure
from yoyackbot.message_store import SQLiteMessageStore
from yoyackbot.range_collection import CollectionError, CollectionFailure
from yoyackbot.speaker_names import with_guild_names
from yoyackbot.summary_window import ShortenedRange, SummaryInput
from yoyackbot.watch_store import SQLiteWatchStore, WatchStoreError

# One debounce window, a worker tick and a short HTTP allowance.
EDIT_WAIT_SECONDS = 3.5


class BackfillNotReady(CollectionUnavailable):
    """The first full collection or a gap repair has not completed."""

    notice: str | None = None
    idiom_notice: str | None = None


class SelectionNotReady(BackfillNotReady):
    """Only the messages chosen for this request are pending or stale."""

    def __init__(self, *, pending: bool) -> None:
        super().__init__("A selected message is pending or has changed")
        self.pending = pending
        self.notice = (
            "✏️ 선택한 대화에 수정 여부를 확인 중인 메시지가 있소. 잠시 후 다시 시도하시오."
            if pending else "✏️ 선택한 대화가 수정되거나 삭제되었소. 다시 시도하시오."
        )
        self.idiom_notice = (
            "✏️ 최근 대화에 수정 여부를 확인 중인 메시지가 있어. 잠시 뒤에 다시 불러줘."
            if pending else "✏️ 최근 대화가 수정되거나 삭제됐어. 다시 불러줘."
        )


@dataclass(frozen=True)
class CacheCollectionOutcome(CollectionOutcome):
    """Keep the verified cache generation attached to this immutable selection."""

    cache_generation: tuple[str, int] | None = None
    shortened: ShortenedRange | None = None
    # The raw messages remain the comparison baseline for edits, deletions and publication.
    summary_messages: tuple[MessageRecord, ...] | None = None


class CacheOnlyCollector:
    def __init__(
        self, watches: SQLiteWatchStore, messages: SQLiteMessageStore,
        backfills: SQLiteBackfillStore, *, retention_days: int = 30,
        max_days: int = 30, max_count: int = 1000, max_content_bytes: int = 1_000_000,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if min(retention_days, max_days, max_count, max_content_bytes) < 1:
            raise ValueError("Collection limits must be positive")
        self.watches = watches
        self.messages = messages
        self.backfills = backfills
        self.retention_days = retention_days
        self.max_days = max_days
        self.max_count = max_count
        self.max_content_bytes = max_content_bytes
        self.clock = clock or (lambda: datetime.now(UTC))

    def cutoff(self) -> datetime:
        return self.clock() - timedelta(days=self.retention_days)

    async def generation(
        self, guild_id: int, channel_id: int, *, selected: tuple[MessageRecord, ...] = (),
    ) -> tuple[str, int] | None:
        """Read phase, validation generation and pending ranges in one DB snapshot."""
        try:
            state, generation, pending = await asyncio.to_thread(
                self.backfills.readiness_snapshot, guild_id, channel_id, cutoff=self.cutoff(),
                selected=selected,
            )
        except BackfillError as exc:
            if exc.kind in ("edit_pending", "selection_changed"):
                raise SelectionNotReady(pending=exc.kind == "edit_pending") from exc
            raise CollectionUnavailable("Cache verification state is unavailable") from exc
        if not summary_ready(state) or pending:
            return None
        assert state is not None
        return state.token, generation

    async def ready(self, guild_id: int, channel_id: int) -> bool:
        """True only when the channel is past initial collection and any gap recheck."""
        return await self.generation(guild_id, channel_id) is not None

    async def validate_selection(
        self, guild_id: int, channel_id: int,
        generation: tuple[str, int] | None, messages: tuple[MessageRecord, ...],
    ) -> None:
        """Protect the model and publisher against edits, deletes, reconnects and expiry."""
        if generation is None or await self.generation(
            guild_id, channel_id, selected=messages,
        ) != generation:
            raise BackfillNotReady("Cache verification changed during this request")
        cutoff = self.cutoff()
        if any(message.created_at < cutoff for message in messages):
            raise LongRangeError(LongRangeFailure.TOO_OLD)

    async def collect(
        self, channel: discord.TextChannel, *, guild_id: int, channel_id: int,
        request: RangeRequest,
        can_continue: Callable[[], Awaitable[bool]] | None = None,
        summary_input: SummaryInput | None = None,
    ) -> CollectionOutcome:
        """Give only affected requests one chance to reselect before model admission."""
        try:
            return await self._select(
                channel, guild_id, channel_id, request, can_continue, summary_input,
            )
        except SelectionNotReady as exc:
            if not exc.pending:
                raise
        await asyncio.sleep(EDIT_WAIT_SECONDS)
        # Re-read even for count requests: a confirmed deletion changes the Nth message.
        return await self._select(channel, guild_id, channel_id, request, can_continue, summary_input)

    async def _select(
        self, channel: discord.TextChannel, guild_id: int, channel_id: int,
        request: RangeRequest, can_continue: Callable[[], Awaitable[bool]] | None,
        summary_input: SummaryInput | None = None,
    ) -> CollectionOutcome:
        if (
            getattr(channel, "type", None) is not discord.ChannelType.text
            or getattr(channel, "id", None) != channel_id
            or getattr(getattr(channel, "guild", None), "id", None) != guild_id
        ):
            raise CollectionError(CollectionFailure.CHANNEL_MISMATCH)
        try:
            version, selected = await asyncio.to_thread(self.watches.snapshot, guild_id)
            if channel_id not in selected:
                raise CollectionError(CollectionFailure.UNWATCHED)
            generation = await self.generation(guild_id, channel_id)
            if generation is None:
                raise BackfillNotReady("Initial collection is not complete")
            if can_continue is not None and not await can_continue():
                raise CollectionError(CollectionFailure.WATCH_CHANGED)
            floor = self.cutoff()
            if request.kind is RequestKind.TIME:
                assert request.start is not None
                if request.start < max(
                    request.accepted_at - timedelta(days=self.retention_days),
                    request.accepted_at - timedelta(days=self.max_days),
                ):
                    raise LongRangeError(LongRangeFailure.TOO_OLD)
                start = min(request.accepted_at, max(request.start, floor))
            else:
                assert request.count is not None
                if request.count > self.max_count:
                    raise CountError(CountFailure.INVALID_COUNT)
                start = min(request.accepted_at, max(
                    floor, request.accepted_at - timedelta(days=self.max_days),
                ))
            shortened = None
            summary_rows = None
            if summary_input is not None:
                # One bounded read, newest first. The extra row proves a wider interval
                # would overflow, even if its older portion was never loaded.
                rows = await asyncio.to_thread(
                    self.messages.latest, guild_id, channel_id, start, request.accepted_at,
                    request.count or self.max_content_bytes // MIN_MESSAGE_LINE_BYTES + 1,
                    exclude_id=request.trigger_message_id, max_bytes=self.max_content_bytes,
                    anchor_message_id=request.anchor_message_id, include_overflow=True,
                )
                originals = tuple(reversed(rows))
                named = await with_guild_names(channel.guild, originals)
                summary_rows, shortened = await asyncio.to_thread(
                    summary_input.fit, request, named,
                    max_bytes=self.max_content_bytes, max_count=self.max_count,
                )
                # fit always returns a contiguous suffix. Never compare a new nickname
                # against the one stored when the message was originally observed.
                selected_rows = originals[len(originals) - len(summary_rows):]
                if shortened is not None:
                    request = shortened.request
                    start = request.start or selected_rows[0].created_at
            elif request.kind is RequestKind.TIME:
                selected_rows = tuple(
                    row for row in await asyncio.to_thread(
                        self.messages.recent, guild_id, channel_id, start, request.accepted_at,
                        exclude_id=request.trigger_message_id, max_bytes=self.max_content_bytes,
                    )
                    if request.anchor_message_id is None or row.created_at > start
                    or row.message_id >= request.anchor_message_id
                )
            else:
                assert request.count is not None
                rows = await asyncio.to_thread(
                    self.messages.latest, guild_id, channel_id, start, request.accepted_at,
                    request.count, exclude_id=request.trigger_message_id,
                    max_bytes=self.max_content_bytes,
                )
                selected_rows = tuple(sorted(rows, key=lambda row: (row.created_at, row.message_id)))
            shortage = 0
            searched_since = start
            if request.kind is RequestKind.COUNT:
                assert request.count is not None
                shortage = request.count - len(selected_rows)
                searched_since = start if shortage else selected_rows[0].created_at
            if sum(len(row.content.encode("utf-8")) for row in selected_rows) > self.max_content_bytes:
                raise ConversationTooLarge("Cached conversation exceeds configured input size")
            final_version, final_selected = await asyncio.to_thread(self.watches.snapshot, guild_id)
            if (
                version != final_version or channel_id not in final_selected
                or (can_continue is not None and not await can_continue())
            ):
                raise CollectionError(CollectionFailure.WATCH_CHANGED)
            # A read can wait on SQLite while the retention boundary advances. Removing
            # expired rows respects policy; pending/unverified rows are never filtered away.
            final_floor = self.cutoff()
            selected_rows = tuple(row for row in selected_rows if row.created_at >= final_floor)
            if summary_rows is not None:
                summary_rows = summary_rows[len(summary_rows) - len(selected_rows):]
            await self.validate_selection(guild_id, channel_id, generation, selected_rows)
            searched_since = min(request.accepted_at, max(searched_since, final_floor))
            if request.kind is RequestKind.COUNT:
                assert request.count is not None
                shortage = request.count - len(selected_rows)
            return CacheCollectionOutcome(
                selected_rows, shortage, searched_since, 0, False,
                cache_count=len(selected_rows), history_count=0,
                cache_generation=generation, shortened=shortened, summary_messages=summary_rows,
            )
        except WatchStoreError as exc:
            raise CollectionUnavailable("Channel settings are unavailable") from exc
