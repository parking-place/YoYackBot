"""Resolve ambiguous human edits without holding the Gateway lock during HTTP."""

import asyncio
import logging
import time
from collections import Counter
from collections.abc import Callable

import discord
from aiohttp import ClientError

from yoyackbot.backfill import _record
from yoyackbot.edit_store import EditCheck, next_edit, resolve_edit, retry_edit
from yoyackbot.message_store import SQLiteMessageStore

LOGGER = logging.getLogger(__name__)


class EditWorker:
    """Verify one live event at a time, never scan History on a failed lookup."""

    def __init__(
        self, store: SQLiteMessageStore, ready: asyncio.Event,
        channel_for: Callable[[int, int], discord.TextChannel | None],
    ) -> None:
        self.store = store
        self.ready = ready
        self.channel_for = channel_for
        self.counts: Counter[str] = Counter()
        self._last_report = time.monotonic()

    async def _verify(self, check: EditCheck) -> str:
        guild_id, channel_id = check.guild_id, check.channel_id
        channel = self.channel_for(guild_id, channel_id)
        if channel is None:
            return await asyncio.to_thread(retry_edit, self.store, check, permission=True)
        try:
            async with asyncio.timeout(15):
                message = await channel.fetch_message(check.message_id)
        except discord.NotFound as exc:
            if exc.code != 10008:  # Unknown channel is not evidence of a deleted message.
                return await asyncio.to_thread(retry_edit, self.store, check, permission=True)
            record = None
        except discord.Forbidden:
            return await asyncio.to_thread(retry_edit, self.store, check, permission=True)
        except (discord.DiscordException, ClientError, OSError, KeyError, ValueError):
            return await asyncio.to_thread(retry_edit, self.store, check)
        else:
            try:
                if (
                    message.guild is None or message.guild.id != guild_id
                    or message.channel.id != channel_id or message.id != check.message_id
                ):
                    return await asyncio.to_thread(retry_edit, self.store, check)
                # Apply the same human, webhook and command filters as a History page.
                record = _record(message, guild_id, channel_id)
            except (AttributeError, TypeError, ValueError):
                return await asyncio.to_thread(retry_edit, self.store, check)
            if record is None:
                return await asyncio.to_thread(retry_edit, self.store, check)
        if not self.ready.is_set():
            # The next Gateway session discards the old queue before processing events.
            return "disconnected"
        if self.channel_for(guild_id, channel_id) is None:
            return await asyncio.to_thread(retry_edit, self.store, check, permission=True)
        return await asyncio.to_thread(resolve_edit, self.store, check, record)

    async def step(self) -> bool:
        if not self.ready.is_set():
            return False
        check = await asyncio.to_thread(next_edit, self.store)
        if check is None or not self.ready.is_set():
            return False
        result = await self._verify(check)
        self.counts[result] += 1
        return True

    def report(self) -> None:
        """Only fixed event names and totals, never message data or identifiers."""
        self.counts.update(self.store.drain_edit_counts())
        if self.counts:
            LOGGER.info("edit_checks %s", " ".join(
                f"{key}={count}" for key, count in sorted(self.counts.items())
            ))
            self.counts.clear()
        self._last_report = time.monotonic()

    async def run(self) -> None:
        LOGGER.info("edit_worker_started")
        try:
            while True:
                await self.ready.wait()
                try:
                    worked = await self.step()
                    if time.monotonic() - self._last_report >= 60:
                        self.report()
                    await asyncio.sleep(0.25 if worked else 1)
                except Exception:  # noqa: BLE001 - failures may contain private payloads
                    LOGGER.warning("edit_worker_deferred")
                    await asyncio.sleep(5)
        finally:
            self.report()
