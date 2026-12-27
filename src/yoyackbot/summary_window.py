"""Choose a recent, contiguous summary window before entering the model queue."""

from bisect import bisect_left
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from functools import cache

from yoyackbot.domain import MessageRecord, RangeRequest, RequestKind
from yoyackbot.input_files import (
    MIN_MESSAGE_LINE_BYTES,
    ConversationTooLarge,
    serialize_conversation,
)
from yoyackbot.parser import OptionKind
from yoyackbot.scope import RangeScope

SUMMARY_RANGE_LABEL = "선택한 대화"


@dataclass(frozen=True)
class ShortenedRange:
    request: RangeRequest
    scope: RangeScope


def _largest(limit: int, fits: Callable[[int], bool]) -> int:
    """Find the largest affordable whole number of units, or zero."""
    low, high = 0, limit
    while low < high:
        middle = (low + high + 1) // 2
        if fits(middle):
            low = middle
        else:
            high = middle - 1
    return low


@dataclass(frozen=True)
class SummaryInput:
    channel_name: str
    note: str | None

    def fit(
        self, request: RangeRequest, rows: tuple[MessageRecord, ...], *,
        max_bytes: int, max_count: int,
    ) -> tuple[tuple[MessageRecord, ...], ShortenedRange | None]:
        """Rows are oldest first and may include one older row that exceeded the read budget.

        Test the actual numbered JSONL including names, reply references and the request note.
        Never split a message or move the end of the interval while searching.
        """
        @cache
        def fits(count: int) -> bool:
            if count == 0:
                return True
            selected = rows[-count:]
            if (count * MIN_MESSAGE_LINE_BYTES > max_bytes
                    or sum(len(row.content.encode()) for row in selected) > max_bytes):
                return False
            try:
                serialize_conversation(
                    selected, channel_name=self.channel_name, range_label=SUMMARY_RANGE_LABEL,
                    trigger_message_id=request.trigger_message_id, max_bytes=max_bytes,
                    request_note=self.note, number_messages=True,
                )
            except ConversationTooLarge:
                return False
            return True

        if fits(len(rows)):
            return rows, None
        end = request.accepted_at
        trigger = request.trigger_message_id
        if request.kind is RequestKind.TIME:
            assert request.start is not None

            def count_since(span: timedelta) -> int:
                return len(rows) - bisect_left(rows, end - span, key=lambda row: row.created_at)

            for kind, unit in (
                (OptionKind.HOURS, timedelta(hours=1)), (OptionKind.MINUTES, timedelta(minutes=1)),
            ):
                limit = (end - request.start) // unit
                if kind is OptionKind.MINUTES:
                    limit = min(limit, 59)
                value = _largest(limit, lambda n, unit=unit: fits(count_since(unit * n)))
                count = count_since(unit * value)
                if count:
                    reduced = RangeRequest(
                        RequestKind.TIME, end, start=end - unit * value, trigger_message_id=trigger,
                    )
                    return rows[-count:], ShortenedRange(reduced, RangeScope(kind, value))
        # A burst in a single minute (or a long quiet gap) may have no usable time window.
        count = _largest(min(max_count, len(rows) - 1), fits)
        if not count:
            raise ConversationTooLarge("No recent message fits in the summary input")
        reduced = RangeRequest(RequestKind.COUNT, end, count=count, trigger_message_id=trigger)
        return rows[-count:], ShortenedRange(reduced, RangeScope(OptionKind.COUNT, count))
