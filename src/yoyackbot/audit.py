"""Low-priority verification of retained History after a successful Gateway resume."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

import discord

from yoyackbot.backfill import (
    BackfillPageScheduler,
    BackfillState,
    HistoryPage,
    InitialBackfill,
    summary_ready,
)
from yoyackbot.message_store import (
    _SELECT_WITH_REPLY,
    SQLiteMessageStore,
    _microseconds,
    _record,
)

LOGGER = logging.getLogger(__name__)
Watch = tuple[int, int, str]


@dataclass
class _Sweep:
    end: datetime
    before: int
    retry_at: datetime


class ResumeAudit:
    """One coalesced pass per watch. Restart recovery already verifies the entire cache."""

    def __init__(
        self, worker: InitialBackfill, scheduler: BackfillPageScheduler,
        resolve: Callable[[int, int], discord.TextChannel | None],
        *, active: Callable[[int, int], Awaitable[bool]] | None = None,
    ) -> None:
        self.worker = worker
        self.scheduler = scheduler
        self.resolve = resolve
        self.active = active
        self._requested = False
        self._runs: dict[Watch, _Sweep] = {}
        self._completed: dict[Watch, datetime] = {}
        self._task: asyncio.Task[None] | None = None
        self._next_tick: datetime | None = None

    def schedule(self) -> None:
        self._requested = True

    def tick(self) -> asyncio.Task[None] | None:
        """The foreground loop calls this only when idle. Never await History in that loop."""
        now = self.worker.clock()
        if (
            (not self._requested and not self._runs)
            or (self._task is not None and not self._task.done())
            or (self._next_tick is not None and now < self._next_tick)
        ):
            return None
        self._next_tick = now + timedelta(seconds=3)
        self._task = asyncio.create_task(self._step(now))
        return self._task

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    def _watches(self) -> list[Watch]:
        with self.worker.store.watches._connection() as db:
            return db.execute(
                "SELECT guild_id, channel_id, token FROM backfill_state "
                "JOIN watched_channels USING (guild_id, channel_id)"
            ).fetchall()

    async def _step(self, now: datetime) -> None:
        run = None
        try:
            if self._requested:
                self._requested = False
                watches = await asyncio.to_thread(self._watches)
                active = set(watches)
                self._completed = {
                    k: at for k, at in self._completed.items()
                    if k in active and now < at + timedelta(days=1)
                }
                self._runs = {k: v for k, v in self._runs.items() if k in active}
                for key in watches:
                    if key not in self._completed and key not in self._runs:
                        before = discord.utils.time_snowflake(now, high=True) + 1
                        self._runs[key] = _Sweep(now, before, now)
            key = next((k for k, v in self._runs.items() if v.retry_at <= now), None)
            if key is None:
                return
            # Rotate even on failure. An inaccessible channel cannot starve another one.
            run = self._runs.pop(key)
            self._runs[key] = run
            await self.scheduler.run(key[0], lambda: self._page(key, run))
        except Exception:  # noqa: BLE001 - the optional task must not affect recovery
            if run is None:
                self._requested = True
            else:
                run.retry_at = now + timedelta(minutes=1)
            LOGGER.warning("resume_audit_page_deferred")

    async def _page(self, key: Watch, run: _Sweep) -> bool:
        guild, channel_id, token = key
        cutoff = self.worker.clock() - timedelta(days=self.worker.retention_days)
        state, _, pending = await asyncio.to_thread(
            self.worker.store.readiness_snapshot, guild, channel_id, cutoff=cutoff,
        )
        if state is None or state.token != token:
            self._runs.pop(key)
            return False
        channel = self.resolve(guild, channel_id)
        if channel is None or pending or not summary_ready(state):
            run.retry_at = self.worker.clock() + timedelta(minutes=1)
            return False
        if self.active and await self.active(guild, channel_id):
            return False
        async with asyncio.timeout(60):
            page = await self.worker.read_page(
                channel, state, before=run.before,
                start_us=_microseconds(cutoff), end_us=_microseconds(run.end),
                can_continue=lambda: self.resolve(guild, channel_id) is not None,
            )
        if self.active and await self.active(guild, channel_id):
            return False
        if not await asyncio.to_thread(self._commit, state, run, page):
            return False
        if page.exhausted:
            self._runs.pop(key)
            self._completed[key] = self.worker.clock()
            LOGGER.info("resume_audit_completed")
        else:
            run.before = page.next_cursor
        return True

    def _commit(self, state: BackfillState, run: _Sweep, page: HistoryPage) -> bool:
        """Discard stale responses. Only a real change invalidates a running summary."""
        key = (state.guild_id, state.channel_id, state.token, state.started_us)
        with self.worker.store.watches._connection() as db, db:
            db.execute("BEGIN IMMEDIATE")
            now = self.worker.clock()
            cutoff = _microseconds(now - timedelta(days=self.worker.retention_days))
            current = db.execute(
                "SELECT 1 FROM backfill_state b JOIN watched_channels USING (guild_id, channel_id) "
                "WHERE b.guild_id=? AND b.channel_id=? AND b.token=? AND b.started_us=? "
                "AND b.phase='ready' AND b.blocked_reason IS NULL "
                "AND (b.first_watch=0 OR b.ready_notice_id IS NOT NULL) "
                "AND NOT EXISTS (SELECT 1 FROM coverage_recheck c WHERE c.guild_id=b.guild_id "
                "AND c.channel_id=b.channel_id AND c.end_us>?)", (*key, cutoff),
            ).fetchone()
            if not current:
                return False
            # Restrict the channel/time index to this page; ID bounds split equal milliseconds.
            start = _microseconds(discord.utils.snowflake_time(page.lower_id))
            last_ms = discord.utils.snowflake_time(run.before - 1)
            end = _microseconds(min(run.end, last_ms + timedelta(milliseconds=1)))
            if max(start, cutoff) >= end or page.lower_id >= run.before:
                return True

            def snapshot():
                # Ignore observation timestamps and bound the comparison to a page.
                rows = db.execute(
                    _SELECT_WITH_REPLY + "WHERE m.guild_id=? AND m.channel_id=? "
                    "AND m.message_id>=? AND m.message_id<? AND m.created_at_us>=? "
                    "AND m.created_at_us<? ORDER BY m.created_at_us DESC, m.message_id DESC LIMIT 101",
                    (state.guild_id, state.channel_id, page.lower_id, run.before,
                     max(start, cutoff), end),
                )
                return tuple(replace(_record(row), cached_at=None) for row in rows)

            before = snapshot()
            if before == page.records:
                return True
            deleted = SQLiteMessageStore._reconcile_page(
                db, state.guild_id, state.channel_id, page.records,
                lower_id=page.lower_id, before_id=run.before,
                start_us=start, end_us=end, fetched_after_us=page.fetched_after_us,
                cached_at=now, cutoff_us=cutoff,
            )
            if deleted or before != snapshot():
                db.execute(
                    "UPDATE backfill_state SET started_us=started_us+1 "
                    "WHERE guild_id=? AND channel_id=? AND token=? AND started_us=?", key,
                )
                db.execute(
                    "UPDATE backfill_progress SET run_started_us=run_started_us+1 "
                    "WHERE guild_id=? AND channel_id=? AND token=? AND run_started_us=?", key,
                )
            return True
