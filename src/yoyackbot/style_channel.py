"""Per-server destination for public /말투분석 reports, independent of collection."""

from collections.abc import Iterable
from pathlib import Path
from time import time_ns

from yoyackbot.watch_store import SQLiteWatchStore


class SQLiteStyleChannelStore:
    """No row means the server has not configured a destination."""

    def __init__(self, path: Path) -> None:
        self._db = SQLiteWatchStore(path)

    def get(self, guild_id: int) -> int | None:
        with self._db._connection() as connection:
            row = connection.execute(
                "SELECT channel_id FROM guild_style_channels WHERE guild_id=?", (guild_id,),
            ).fetchone()
        return row[0] if row else None

    def set(self, guild_id: int, channel_id: int | None) -> None:
        if channel_id is None:
            self.remove_guild(guild_id)
            return
        _check_id(guild_id)
        _check_id(channel_id)
        with self._db._connection() as connection, connection:
            connection.execute(
                "INSERT INTO guild_style_channels (guild_id, channel_id, updated_us) "
                "VALUES (?, ?, ?) ON CONFLICT(guild_id) DO UPDATE SET "
                "channel_id=excluded.channel_id, updated_us=excluded.updated_us",
                (guild_id, channel_id, time_ns() // 1_000),
            )

    def remove_channel(self, guild_id: int, channel_id: int) -> bool:
        """A delayed channel deletion must not clear a new destination."""
        _check_id(guild_id)
        _check_id(channel_id)
        with self._db._connection() as connection, connection:
            return connection.execute(
                "DELETE FROM guild_style_channels WHERE guild_id=? AND channel_id=?",
                (guild_id, channel_id),
            ).rowcount == 1

    def remove_guild(self, guild_id: int) -> None:
        _check_id(guild_id)
        with self._db._connection() as connection, connection:
            connection.execute("DELETE FROM guild_style_channels WHERE guild_id=?", (guild_id,))

    def keep_only(self, guild_ids: Iterable[int]) -> int:
        """Prune servers left while offline. Ignore an empty Gateway snapshot."""
        present = set(guild_ids)
        if not present:
            return 0
        for guild_id in present:
            _check_id(guild_id)
        marks = ",".join("?" for _ in present)
        with self._db._connection() as connection, connection:
            return connection.execute(
                f"DELETE FROM guild_style_channels WHERE guild_id NOT IN ({marks})", tuple(present),
            ).rowcount


def _check_id(value: int) -> None:
    if type(value) is not int or not 0 < value < 2**63:
        raise ValueError("Expected a positive Discord identifier")
