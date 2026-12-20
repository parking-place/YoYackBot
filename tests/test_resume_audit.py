"""Idle History checks must leave usable channels open and discard superseded pages."""

import asyncio
import sqlite3
from datetime import timedelta

import pytest
from test_p2_backfill import NOW, Pages, finish, message, record, setup

from yoyackbot.audit import ResumeAudit
from yoyackbot.backfill import BackfillPageScheduler, InitialBackfill, summary_ready


async def check_once(audit):
    audit.schedule()
    task = audit.tick()
    if task is not None:
        await task


def test_audit_repairs_old_cache_and_invalidates_only_changed_selections(tmp_path):
    now, _, store, messages, channel = setup(tmp_path)
    edited = message(NOW - timedelta(days=10), 1)
    deleted = message(NOW - timedelta(days=8), 2)
    missing = message(NOW - timedelta(days=6), 3)
    source = Pages([edited, deleted])
    worker = InitialBackfill(store, source)
    audit = ResumeAudit(worker, BackfillPageScheduler(), lambda *_: channel)

    def generation():
        state, current, pending = store.readiness_snapshot(1, 99, cutoff=now[0] - timedelta(days=30))
        assert summary_ready(state) and not pending
        return current

    async def scenario():
        await finish(worker, store, channel)
        original = generation()
        edited.content, edited.edited_at = "수정된 대화", NOW - timedelta(minutes=5)
        source.items = [edited, missing]
        source.calls.clear()
        await check_once(audit)
        rows = messages.recent(1, 99, NOW - timedelta(days=30), NOW)
        assert [(r.message_id, r.content) for r in rows] == [
            (edited.id, edited.content), (missing.id, missing.content),
        ]
        repaired = generation()
        assert repaired > original
        now[0] += timedelta(hours=23)
        await check_once(audit)
        assert len(source.calls) == 1
        now[0] += timedelta(hours=1, seconds=1)
        await check_once(audit)
        assert len(source.calls) == 2 and generation() == repaired
        await audit.close()

    asyncio.run(scenario())


def test_repeated_resumes_continue_one_page_per_idle_tick(tmp_path):
    now, _, store, messages, channel = setup(tmp_path)
    pages = Pages([message(NOW - timedelta(days=day), day) for day in (1, 2, 3)])
    worker = InitialBackfill(store, pages, page_size=2)
    audit = ResumeAudit(worker, BackfillPageScheduler(), lambda *_: channel)

    async def scenario():
        await finish(InitialBackfill(store, Pages()), store, channel)
        await check_once(audit)
        assert len(pages.calls) == 1 and summary_ready(store.get(1, 99))
        audit.schedule()
        assert audit.tick() is None
        now[0] += timedelta(seconds=4)
        await check_once(audit)
        assert len(pages.calls) == 2 and pages.calls[1][0] == pages.items[1].id
        assert len(messages.recent(1, 99, NOW - timedelta(days=30), NOW)) == 3
        await audit.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "change", ["unwatch", "token", "generation", "permission", "pending", "live_delete", "busy"],
)
def test_late_page_cannot_restore_obsolete_messages(tmp_path, change):
    now, path, store, messages, channel = setup(tmp_path)
    stale = message(NOW - timedelta(days=4), 1)
    entered, release = asyncio.Event(), asyncio.Event()

    class Delayed(Pages):
        async def fetch_page(self, *args, **kwargs):
            page = await super().fetch_page(*args, **kwargs)
            entered.set()
            await release.wait()
            return page

    async def scenario():
        current = channel
        busy = False

        async def active(*_):
            return busy

        initial = InitialBackfill(store, Pages())
        await finish(initial, store, channel)
        audit = ResumeAudit(
            InitialBackfill(store, Delayed([stale])), BackfillPageScheduler(), lambda *_: current,
            active=active,
        )
        audit.schedule()
        task = audit.tick()
        try:
            await asyncio.wait_for(entered.wait(), 2)
            assert summary_ready(store.get(1, 99))
            if change == "unwatch":
                store.watches.remove_channel(1, 99)
            elif change == "token":
                # A replacement watch may become ready at exactly the same clock tick.
                with sqlite3.connect(path) as connection:
                    connection.execute("UPDATE backfill_state SET token='replacement'")
            elif change == "generation":
                store.schedule_ready_recheck(end=now[0])
                await finish(initial, store, channel)
            elif change == "permission":
                current = None
            elif change == "busy":
                busy = True
            elif change == "pending":
                with sqlite3.connect(path) as connection:
                    connection.execute(
                        "INSERT INTO coverage_recheck VALUES (1, 99, ?, ?, 'synthetic')",
                        (int(stale.created_at.timestamp() * 1e6), int(NOW.timestamp() * 1e6)),
                    )
            else:
                messages.upsert(record(stale), cached_at=NOW)
                messages.delete_many(1, 99, {stale.id})
            release.set()
            await task
            assert messages.recent(1, 99, NOW - timedelta(days=30), NOW) == []
        finally:
            await audit.close()

    asyncio.run(scenario())
