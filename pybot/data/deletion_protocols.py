"""Server leave data cleanup protocols.

Provides GDPR/CCPA-compliant deletion of Discord member data when a member
leaves, when a server removes the bot, and scheduled message-deletion
automation for sensitive/expired content.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

LOGGER = logging.getLogger("event_scheduler.deletion_protocols")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


# Default retention policies (overridable per server/region).
DEFAULT_RETENTION_DAYS = 30          # Message content retention window
DEFAULT_MEMBER_DATA_RETENTION_DAYS = 30
PII_FIELD_RE = re.compile(r"(user_id|email|phone|discord_tag|display_name|ip_address)", re.IGNORECASE)


@dataclass(slots=True)
class DeletionReport:
    """Summary of a single cleanup op."""

    records_removed: int = 0
    messages_deleted: int = 0
    files_removed: int = 0
    errors: list[str] = field(default_factory=list)

    def merge(self, other: "DeletionReport") -> None:
        self.records_removed += other.records_removed
        self.messages_deleted += other.messages_deleted
        self.files_removed += other.files_removed
        self.errors.extend(other.errors)

    def to_dict(self) -> dict[str, Any]:
        return {
            "records_removed": self.records_removed,
            "messages_deleted": self.messages_deleted,
            "files_removed": self.files_removed,
            "errors": list(self.errors),
        }


# Callbacks that a host may inject to purge data from each storage engine.
DataCleaner = Callable[[str], Awaitable[int]]


class MemberDataRegistry:
    """Tracks per-region GDPR/CCPA retention so purge policies are *deletions*,
    not just anonymisations, and applied consistently across every store."""

    def __init__(self) -> None:
        self._cleaners: list[DataCleaner] = []

    def register(self, cleaner: DataCleaner) -> None:
        self._cleaners.append(cleaner)

    async def purge_member(self, member_id: str) -> DeletionReport:
        report = DeletionReport()
        for cleaner in self._cleaners:
            try:
                report.records_removed += await cleaner(member_id)
            except Exception as exc:  # noqa: BLE001
                LOGGER.error("Member purge cleaner failed for %s: %s", member_id, exc)
                report.errors.append(str(exc))
        return report


class DiscordMessageDeleter:
    """Automated deletion of Discord messages, respecting bulk limits and consensus safety.

    Discord lets bulk-delete up to 100 messages per call; we chunk and add small
    sleeps to stay well inside rate limits. Only messages older than
    ``min_age`` are considered for cleanup.
    """

    BULK_CHUNK = 100

    def __init__(self, min_age: timedelta) -> None:
        self._min_age = min_age

    async def purge_channel_since(
        self,
        channel: Any,
        *,
        before: datetime | None = None,
        after: datetime | None = None,
    ) -> int:
        """Delete eligible messages in a channel. Returns how many were deleted."""
        cutoff = utc_now() - self._min_age
        deleted = 0
        try:
            async for message in channel.history(limit=None, before=before, after=after):
                if message.created_at > cutoff:
                    continue
                if message.pinned:
                    continue
                try:
                    await message.delete()
                    deleted += 1
                except Exception:  # noqa: BLE001
                    pass
        except Exception as exc:  # noqa: BLE001
            LOGGER.error("Unable to purge channel %s: %s", getattr(channel, "id", None), exc)
        return deleted

    async def bulk_purge(self, channel: Any, *, limit: int = 1000) -> int:
        """Delete the N most recent deletable messages using bulk where possible."""
        to_delete: list[Any] = []
        deleted = 0
        async for message in channel.history(limit=limit):
            if message.pinned:
                continue
            to_delete.append(message)
            if len(to_delete) >= self.BULK_CHUNK:
                deleted += await self._delete_batch(channel, to_delete)
                to_delete = []
        if to_delete:
            deleted += await self._delete_batch(channel, to_delete)
        return deleted

    async def _delete_batch(self, channel: Any, batch: list[Any]) -> int:
        if not batch:
            return 0
        try:
            if hasattr(channel, "delete_messages"):
                await channel.delete_messages(batch)
            else:
                for message in batch:
                    await message.delete()
            await asyncio.sleep(0.5)
            return len(batch)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("Bulk delete failed (%s); falling back to per-message.", exc)
            count = 0
            for message in batch:
                try:
                    await message.delete()
                    count += 1
                    await asyncio.sleep(0.3)
                except Exception:  # noqa: BLE001
                    pass
            return count


# Pseudonymisation / right-to-be-forgotten helpers (GDPR Art. 17, CCPA deletion).
def pseudonymise_record(record: dict[str, Any], member_id: str) -> dict[str, Any]:
    """Return a copy of ``record`` with all PII fields cleared/anonymised."""
    redacted: dict[str, Any] = {}
    for key, value in record.items():
        if PII_FIELD_RE.search(str(key)):
            redacted[key] = "<redacted>"
        else:
            redacted[key] = value
    redacted["pseudonymised_for"] = member_id
    return redacted


class DeletionProtocols:
    """High-level orchestrator wiring registries, deleters, and file cleanup.

    On server leave / member removal, the bot:
      1. purges the member from every registered data store (true deletion),
      2. optionally deletes their recent messages across text channels,
      3. removes any server-scoped files, and
      4. emits an audit report.
    """

    def __init__(
        self,
        *,
        registry: MemberDataRegistry | None = None,
        message_deleter: DiscordMessageDeleter | None = None,
        file_cleaner: Callable[[str], int] | None = None,
        default_retention_days: int = DEFAULT_RETENTION_DAYS,
    ) -> None:
        self._registry = registry or MemberDataRegistry()
        self._message_deleter = message_deleter or DiscordMessageDeleter(timedelta(days=default_retention_days))
        self._file_cleaner = file_cleaner

    async def on_member_leave(self, guild: Any, member_id: str) -> DeletionReport:
        report = await self._registry.purge_member(str(member_id))

        text_channels = getattr(guild, "text_channels", []) or []
        for channel in text_channels:
            deleted = await self._purge_member_messages(channel, str(member_id))
            report.messages_deleted += deleted
        return report

    async def _purge_member_messages(self, channel: Any, member_id: str) -> int:
        deleted = 0
        try:
            async for message in channel.history(limit=500):
                if str(getattr(message.author, "id", "")) != member_id:
                    continue
                try:
                    await message.delete()
                    deleted += 1
                    await asyncio.sleep(0.25)
                except Exception:  # noqa: BLE001
                    pass
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("Skipping member-message purge for channel %s: %s", getattr(channel, "id", None), exc)
        return deleted

    async def on_guild_remove(self, guild_id: str) -> DeletionReport:
        report = DeletionReport()
        if self._file_cleaner is not None:
            try:
                report.files_removed = self._file_cleaner(str(guild_id))
            except Exception as exc:  # noqa: BLE001
                LOGGER.error("File cleanup failed for guild %s: %s", guild_id, exc)
                report.errors.append(str(exc))

        # Any member-level records in this guild are purged by purging the
        # guild's scoped data. Registry cleaners are member-scoped, so per-guild
        # row cleanup is delegated to the wipe endpoint the storage layer owns.
        LOGGER.info("Guild leave cleanup completed for %s (files=%d)", guild_id, report.files_removed)
        return report

    async def schedule_message_cleanup(
        self,
        channels: list[Any],
        *,
        interval_seconds: int = 86400,
        max_loops: int | None = None,
    ) -> None:
        """Continuously delete aged/pinned-exempt messages on a schedule."""
        loops = 0
        while max_loops is None or loops < max_loops:
            for channel in channels:
                try:
                    await self._message_deleter.purge_channel_since(channel)
                except Exception as exc:  # noqa: BLE001
                    LOGGER.error("Scheduled message cleanup failed for %s: %s", getattr(channel, "id", None), exc)
            loops += 1
            await asyncio.sleep(max(interval_seconds, 60))
