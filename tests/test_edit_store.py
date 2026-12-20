"""Ordering, retry and persistence of targeted Gateway edit verification."""

import sqlite3
from dataclasses import replace
from datetime import timedelta

import pytest
from test_p2_message_consistency import NOW, message, reconcile, rows, setup_store

from yoyackbot.edit_store import MAX_PENDING, next_edit, resolve_edit, retry_edit
from yoyackbot.message_store import MessageStoreError, SQLiteMessageStore, _microseconds
from yoyackbot.watch_store import SQLiteWatchStore


def pending(store):
    with sqlite3.connect(store.path) as db:
        return db.execute(
            "SELECT message_id, due_us, attempts, observed_us FROM pending_edits ORDER BY message_id"
        ).fetchall()


def ambiguous(store, message_id=100, content="미확인"):
    assert not store.update_content(
        1, 99, message_id, content, edited_at=None, cached_at=store.clock(),
    )


def prepared(tmp_path, *, ready=True, edited_at=None):
    clock = [NOW]
    store = setup_store(tmp_path, clock=lambda: clock[0])
    if ready:
        with sqlite3.connect(store.path) as db:
            db.execute("UPDATE backfill_state SET phase='ready', first_watch=0")
    store.upsert(message(edited_at=edited_at), cached_at=NOW)
    ambiguous(store)
    clock[0] += timedelta(seconds=2)
    check = next_edit(store)
    assert check is not None and check.message_id == 100
    return clock, store, check


@pytest.mark.parametrize("edited_at", [None, NOW])
def test_same_body_only_protects_observation_and_keeps_any_pending_edit(tmp_path, edited_at):
    store = setup_store(tmp_path)
    original = message(edited_at=edited_at)
    store.upsert(original, cached_at=NOW)
    boundary = store.history_boundary(1, 99)
    ambiguous(store, content=original.content)
    assert reconcile(store, [], boundary) == 0
    assert not pending(store) and not store.recheck(1, 99)
    ambiguous(store)
    queued = pending(store)
    before = rows(store)
    ambiguous(store, content=original.content)
    assert pending(store) == queued
    assert rows(store)[0][:3] == before[0][:3]
    assert rows(store)[0][3] > before[0][3]
    assert store.drain_edit_counts() == {"same": 2, "queued": 1}
    assert not store.drain_edit_counts()


def test_bursts_merge_without_pushing_deadline_and_survive_restart(tmp_path):
    clock = [NOW]
    store = setup_store(tmp_path, clock=lambda: clock[0])
    store.upsert(message(), cached_at=NOW)
    ambiguous(store)
    first, = pending(store)
    clock[0] += timedelta(milliseconds=1900)
    for _ in range(3):
        ambiguous(store)
        assert not store.upsert_if_watched(
            message(content="다른 갱신"), expected_version=1, cached_at=clock[0],
        )
    last, = pending(store)
    assert first[:3] == last[:3] == (100, _microseconds(NOW + timedelta(seconds=2)), 0)
    assert first[3] < last[3] and next_edit(store) is None
    assert store.drain_edit_counts() == {"queued": 1, "coalesced": 6}
    with sqlite3.connect(store.path) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (5,)
        assert all(isinstance(value, int) for value in db.execute(
            "SELECT * FROM pending_edits"
        ).fetchone())
    reopened = SQLiteMessageStore(store.path, clock=lambda: clock[0])
    clock[0] += timedelta(milliseconds=100)
    check = next_edit(reopened)
    assert check and next_edit(store) is None
    assert resolve_edit(reopened, check, message()) == "unchanged"
    assert not pending(store) and not store.recheck(1, 99)


@pytest.mark.parametrize("cached", [False, True])
def test_newer_confirmed_event_cancels_check_and_invalidates_late_delete(tmp_path, cached):
    clock, store, check = prepared(tmp_path, edited_at=NOW)
    newer = message(content="확정", edited_at=clock[0])
    if cached:
        assert store.upsert_if_watched(newer, expected_version=1, cached_at=clock[0])
    else:
        assert store.update_content(
            1, 99, 100, newer.content, edited_at=newer.edited_at, cached_at=clock[0],
        )
    assert not pending(store)
    assert resolve_edit(store, check, None) == "stale"
    assert rows(store)[0][1] == newer.content
    assert store.drain_edit_counts() == {"queued": 1, "cancelled": 1}


def test_history_older_than_event_cannot_resolve_it_and_newer_history_can(tmp_path):
    clock = [NOW]
    store = setup_store(tmp_path, clock=lambda: clock[0])
    store.upsert(message(), cached_at=NOW)
    boundary = store.history_boundary(1, 99)
    ambiguous(store)
    fresh = message(content="수정 확인", edited_at=NOW)
    reconcile(store, [fresh], boundary)
    assert pending(store) and rows(store)[0][1] == message().content
    clock[0] += timedelta(seconds=2)
    check = next_edit(store)
    reconcile(store, [fresh], store.history_boundary(1, 99))
    assert rows(store)[0][1] == fresh.content and not pending(store)
    assert resolve_edit(store, check, None) == "stale"


def test_newer_edit_or_resume_during_fetch_retains_work_and_does_not_starve_next_id(tmp_path):
    clock, store, first = prepared(tmp_path)
    store.upsert(message(101), cached_at=clock[0])
    ambiguous(store, 101)
    clock[0] += timedelta(seconds=2)
    second = next_edit(store)
    assert second.message_id == 100
    assert resolve_edit(store, first, None) == "stale"
    ambiguous(store)
    assert resolve_edit(store, second, message(edited_at=NOW)) == "stale"
    other = next_edit(store)
    assert other.message_id == 101
    assert resolve_edit(store, other, message(101)) == "unchanged"
    clock[0] += timedelta(seconds=2)
    third = next_edit(store)
    store.mark_all_watched_recheck(NOW - timedelta(hours=1), clock[0], reason="startup")
    assert retry_edit(store, third) == "stale"
    assert resolve_edit(store, third, None) == "stale"
    assert pending(store)[0][2] == 0
    clock[0] += timedelta(seconds=2)
    current = next_edit(store)
    assert current.started_us > third.started_us
    assert resolve_edit(store, current, message(content="새 본문", edited_at=NOW)) == "updated"
    assert rows(store)[0][1] == "새 본문" and not pending(store)


def test_verified_delete_prevents_late_history_and_cached_resurrection(tmp_path):
    clock, store, check = prepared(tmp_path)
    boundary = store.history_boundary(1, 99)
    assert resolve_edit(store, check, None) == "deleted"
    assert not pending(store)
    reconcile(store, [message()], boundary)
    assert not store.upsert_if_watched(message(), expected_version=1, cached_at=clock[0])
    assert not rows(store)


def test_rewatch_rejects_old_response_even_if_id_is_pending_again(tmp_path):
    clock, store, check = prepared(tmp_path)
    watches = SQLiteWatchStore(store.path)
    watches.replace(1, frozenset({99, 98}))
    assert pending(store)
    watches.remove_channel(1, 99)
    assert not pending(store)
    watches.replace(1, frozenset({99}))
    store.upsert(message(), cached_at=clock[0])
    ambiguous(store)
    assert resolve_edit(store, check, None) == "stale"
    assert pending(store) and rows(store)
    watches.remove_guild(1)
    assert not pending(store)


@pytest.mark.parametrize("prune", [False, True])
def test_retention_is_checked_again_after_fetch(tmp_path, prune):
    clock, store, check = prepared(tmp_path)
    clock[0] += timedelta(days=30)
    if prune:
        assert store.prune_before(clock[0] - timedelta(days=30)) == 1
    assert resolve_edit(store, check, message(content="기한 경과", edited_at=NOW)) == "stale"
    assert not pending(store)
    assert not store.recent(1, 99, NOW - timedelta(days=1), clock[0])


@pytest.mark.parametrize("changes", [
    {"message_id": 101}, {"guild_id": 2}, {"channel_id": 10}, {"author_id": 33},
    {"created_at": NOW - timedelta(minutes=10)}, {"edited_at": NOW - timedelta(hours=2)},
    {"edited_at": NOW + timedelta(minutes=10)}, {"edited_at": NOW - timedelta(seconds=1)},
    {"edited_at": NOW}, {"edited_at": None},
])
def test_wrong_identity_or_inconsistent_revision_cannot_overwrite_cache(tmp_path, changes):
    clock, store, check = prepared(tmp_path, edited_at=NOW)
    original = rows(store)
    wrong = replace(message(content="잘못된 응답", edited_at=clock[0]), **changes)
    assert resolve_edit(store, check, wrong) == "retry"
    assert rows(store) == original and pending(store)[0][2] == 1
    assert not store.recheck(1, 99)


def test_permission_wait_does_not_consume_transient_retry_budget(tmp_path):
    clock, store, check = prepared(tmp_path)
    for _ in range(4):
        assert retry_edit(store, check, permission=True) == "permission"
        assert pending(store)[0][2] == 0 and next_edit(store) is None
        clock[0] += timedelta(seconds=60)
        check = next_edit(store)
    for seconds in (2, 4):
        assert retry_edit(store, check) == "retry"
        assert retry_edit(store, check) == "stale"
        assert next_edit(store) is None
        clock[0] += timedelta(seconds=seconds)
        check = next_edit(store)
    assert not store.recheck(1, 99)
    assert retry_edit(store, check) == "fallback"
    assert not pending(store) and len(store.recheck(1, 99)) == 1
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT reason FROM coverage_recheck").fetchone() == ("edit_fallback",)


@pytest.mark.parametrize("phase", ["history", "overlap"])
@pytest.mark.parametrize("restart", [False, True])
def test_overload_reserves_one_followup_without_rewinding_progress(tmp_path, phase, restart):
    clock, store, _ = prepared(tmp_path, ready=False)
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE backfill_state SET phase=?", (phase,))
        db.execute("UPDATE backfill_progress SET pages=898")
        before = db.execute("SELECT * FROM backfill_state").fetchone()
    for i in range(101, 100 + MAX_PENDING):
        store.upsert(message(i), cached_at=NOW)
        ambiguous(store, i)
    assert len(pending(store)) == MAX_PENDING
    ambiguous(store)
    assert len(pending(store)) == MAX_PENDING
    store.upsert(message(200), cached_at=NOW)
    ambiguous(store, 200)
    for _ in range(5):
        ambiguous(store, 101)
    assert [row[0] for row in pending(store)] == [0]
    assert next_edit(store) is None
    assert store.drain_edit_counts()["overflow"] == 1
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT * FROM backfill_state").fetchone() == before
        assert db.execute("SELECT pages FROM backfill_progress").fetchone() == (898,)
        if not restart:
            db.execute("UPDATE backfill_state SET phase='ready'")
    if restart:
        store.mark_all_watched_recheck(NOW - timedelta(days=30), clock[0], reason="startup")
    assert next_edit(store) is None
    assert not pending(store)
    with sqlite3.connect(store.path) as db:
        reason = "startup" if restart else "edit_fallback"
        assert db.execute("SELECT reason FROM coverage_recheck").fetchall() == [(reason,)]
        assert db.execute("SELECT phase FROM backfill_state").fetchone() == ("history",)


def test_gateway_bulk_delete_and_verified_delete_rollback(tmp_path):
    _, store, check = prepared(tmp_path)
    original = rows(store), pending(store)
    with sqlite3.connect(store.path) as db:
        db.execute(
            "CREATE TRIGGER fail_delete BEFORE DELETE ON messages "
            "BEGIN SELECT RAISE(ABORT, 'private synthetic error'); END"
        )
    with pytest.raises(MessageStoreError, match="^Edit verification failed$"):
        resolve_edit(store, check, None)
    assert (rows(store), pending(store)) == original
    with sqlite3.connect(store.path) as db:
        assert not db.execute("SELECT * FROM deleted_messages").fetchall()
        db.execute("DROP TRIGGER fail_delete")
    assert store.delete_many(1, 99, {100, 101}) == 1
    assert not pending(store)
    assert store.drain_edit_counts() == {"queued": 1, "cancelled": 1}
