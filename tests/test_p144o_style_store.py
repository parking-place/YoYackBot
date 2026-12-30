"""A report destination is a guild setting, independent of the message collection list."""

import json
import sqlite3
from contextlib import closing

import pytest

from yoyackbot.settings_backup import BackupError, backup_settings, restore_settings
from yoyackbot.style_channel import SQLiteStyleChannelStore
from yoyackbot.watch_store import SQLiteWatchStore


def test_destination_survives_reopen_and_watch_changes(tmp_path):
    path = tmp_path / "live.db"
    store = SQLiteStyleChannelStore(path)
    assert store.get(1) is None
    store.set(1, 10)
    watches = SQLiteWatchStore(path)
    assert watches.snapshot(1) == (0, frozenset())
    assert SQLiteStyleChannelStore(path).get(1) == 10
    watches.replace(1, frozenset({10, 11}))
    watches.replace(1, frozenset({11}))
    assert store.get(1) == 10
    store.set(1, None)
    assert store.get(1) is None
    assert watches.snapshot(1) == (2, frozenset({11}))


def test_only_deleting_the_current_destination_clears_it(tmp_path):
    store = SQLiteStyleChannelStore(tmp_path / "live.db")
    store.set(1, 10)
    store.set(2, 20)
    store.set(1, 11)
    assert not store.remove_channel(1, 10)
    assert not store.remove_channel(2, 11)
    assert store.get(1) == 11
    assert store.remove_channel(1, 11)
    assert not store.remove_channel(1, 11)
    assert store.get(1) is None and store.get(2) == 20


def test_guild_cleanup_including_guilds_without_any_watches(tmp_path):
    path = tmp_path / "live.db"
    store = SQLiteStyleChannelStore(path)
    for guild_id in (1, 2, 3, 4):
        store.set(guild_id, 10 * guild_id)
    SQLiteWatchStore(path).remove_guild(2)
    store.remove_guild(3)
    assert store.get(2) is None and store.get(3) is None
    assert store.keep_only([]) == 0
    assert store.keep_only(iter([1, 1])) == 1
    assert store.get(4) is None and store.get(1) == 10


def test_bad_identifiers_cannot_replace_or_reset_a_destination(tmp_path):
    store = SQLiteStyleChannelStore(tmp_path / "live.db")
    store.set(1, 10)
    for bad in (0, -1, True, 2**63):
        with pytest.raises(ValueError):
            store.set(1, bad)
        with pytest.raises(ValueError):
            store.set(bad, None)
    assert store.get(1) == 10


def test_settings_backup_round_trip_preserves_only_configured_destinations(tmp_path):
    path, target = tmp_path / "live.db", tmp_path / "restored.db"
    SQLiteWatchStore(path).replace(1, frozenset({10}))
    store = SQLiteStyleChannelStore(path)
    store.set(2, 20)
    store.set(1, 11)
    store.set(3, 30)
    store.set(3, None)
    backup = backup_settings(path, tmp_path / "backups")
    data = json.loads(backup.read_text())
    assert data["schema"] == 5
    rows = data["style_channels"]
    assert [row[:2] for row in rows] == [[1, 11], [2, 20]]
    assert all(len(row) == 3 and row[2] > 0 for row in rows)
    assert "style_cooldowns" not in data
    restore_settings(backup, target, live_database=path)
    restored = SQLiteStyleChannelStore(target)
    assert restored.get(1) == 11 and restored.get(2) == 20 and restored.get(3) is None
    assert SQLiteWatchStore(target).get(1) == {10}
    archived = backup_settings(target, tmp_path / "backups")
    assert json.loads(archived.read_text())["style_channels"] == rows


def test_older_schema_five_database_and_backup_default_to_no_destination(tmp_path):
    path, target = tmp_path / "live.db", tmp_path / "restored.db"
    SQLiteWatchStore(path).replace(1, frozenset({10}))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP TABLE guild_style_channels")
    backup = backup_settings(path, tmp_path / "backups")
    data = json.loads(backup.read_text())
    assert data.pop("style_channels") == []
    backup.write_text(json.dumps(data))
    restore_settings(backup, target, live_database=path)
    for database in (path, target):
        assert SQLiteStyleChannelStore(database).get(1) is None
        assert SQLiteWatchStore(database).get(1) == {10}


@pytest.mark.parametrize("bad_rows", [
    None, [[1, 2]], [[0, 1, 2]], [[1, False, 2]], [[1, 0, 2]],
    [[1, 2, -1]], [[1, 2**63, 1]], [[1, 2, 1], [1, 3, 2]],
])
def test_malformed_destinations_cannot_create_a_partial_restore(tmp_path, bad_rows):
    path, target = tmp_path / "live.db", tmp_path / "restored.db"
    store = SQLiteStyleChannelStore(path)
    store.set(1, 10)
    backup = backup_settings(path, tmp_path / "backups")
    data = json.loads(backup.read_text())
    data["style_channels"] = bad_rows
    backup.write_text(json.dumps(data))
    with pytest.raises(BackupError):
        restore_settings(backup, target, live_database=path)
    assert not target.exists()
    assert store.get(1) == 10
