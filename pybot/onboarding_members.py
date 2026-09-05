"""Verification Auto-Kick System.

When a member is subject to verification tracking, they are recorded with a
deadline based on role state:
    - UNVERIFIED_ROLE_ID only: UNVERIFIED_TIMEOUT_HOURS (default 24h)
    - UNVERIFIED_ROLE_ID + TRAINING_COMPANY_ROLE_ID: 14 days

Safety guard: recording only happens on on_member_join (not if the role is
manually assigned to an already-established member). A member is considered
a fresh join only if they hold UNVERIFIED_ROLE_ID and no other roles beyond
@everyone at join time.

A background loop runs every 5 minutes. Any member who still holds the
unverified role after their deadline is:
  1. Sent a v2 component DM explaining why they were kicked.
  2. Kicked from the server.
  3. Audit-logged with a v2 component message.

Additional features:
    - Queue audit logs: when verification timing is created/updated due to join
        or role assignment, an audit log is posted with the active deadline.
  - Exemption system: staff can exempt a user from
    auto-kick. Exempt entries are stored per-guild. Exemptions are audit-logged.

When the unverified role is removed from a member their pending record is
deleted.

Configuration (environment variables):
  UNVERIFIED_ROLE_ID          — Discord role ID to watch (required to enable)
    TRAINING_COMPANY_ROLE_ID    — Optional role ID that extends timers to 14 days
  UNVERIFIED_TIMEOUT_HOURS    — Hours before auto-kick (default: 24)
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, cast

import discord

if TYPE_CHECKING:
    from .bot_app import SchedulerBot

LOGGER = logging.getLogger("event_scheduler.unverified_members")

_TRAINING_COMPANY_TIMEOUT_HOURS = 24 * 14
_FIVE_HOUR_REMINDER_MAX_HOURS = 5
_FIVE_HOUR_REMINDER_MIN_HOURS = 4.5


# ── Helpers ───────────────────────────────────────────────────────────────────

def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _to_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _from_iso(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(timezone.utc)


async def _get_audit_channel(bot: "SchedulerBot", channel_id: int) -> discord.TextChannel | None:
    ch = bot.get_channel(channel_id)
    if not isinstance(ch, discord.TextChannel):
        try:
            ch = await bot.fetch_channel(channel_id)
        except (discord.HTTPException, discord.NotFound):
            return None
    return ch if isinstance(ch, discord.TextChannel) else None


# ── Database ──────────────────────────────────────────────────────────────────

class UnverifiedMemberDatabase:
    """SQLite-backed store for pending verification records and exemptions."""

    def __init__(self, path: str) -> None:
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._lock = asyncio.Lock()

    async def setup(self) -> None:
        async with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS pending_verification (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id   TEXT NOT NULL,
                    user_id    TEXT NOT NULL,
                    joined_at  TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    UNIQUE(guild_id, user_id)
                );
                CREATE INDEX IF NOT EXISTS idx_pv_expires
                    ON pending_verification(expires_at);

                CREATE TABLE IF NOT EXISTS verification_exemptions (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id      TEXT NOT NULL,
                    user_id       TEXT NOT NULL,
                    exempted_by   TEXT NOT NULL,
                    exempted_at   TEXT NOT NULL,
                    reason        TEXT,
                    UNIQUE(guild_id, user_id)
                );
                """
            )
            # Backward-compatible migration for existing databases.
            columns = {
                str(row["name"]) for row in self._conn.execute("PRAGMA table_info(pending_verification)")
            }
            if "five_hour_reminded_at" not in columns:
                self._conn.execute("ALTER TABLE pending_verification ADD COLUMN five_hour_reminded_at TEXT")
            if "reminder_message_id" not in columns:
                self._conn.execute("ALTER TABLE pending_verification ADD COLUMN reminder_message_id TEXT")
            if "awaiting_bct_date" not in columns:
                self._conn.execute("ALTER TABLE pending_verification ADD COLUMN awaiting_bct_date INTEGER DEFAULT 0")
            if "bct_extension_applied" not in columns:
                self._conn.execute("ALTER TABLE pending_verification ADD COLUMN bct_extension_applied INTEGER DEFAULT 0")
            self._conn.commit()

    async def close(self) -> None:
        async with self._lock:
            self._conn.close()

    # ── Pending records ───────────────────────────────────────────────────────

    async def add(self, guild_id: str, user_id: str, timeout_hours: int) -> dict[str, str]:
        """Record (or refresh) a member's kick deadline. Returns the stored record."""
        now = _utc_now()
        expires = now + timedelta(hours=timeout_hours)
        async with self._lock:
            self._conn.execute(
                """
                INSERT INTO pending_verification (
                    guild_id,
                    user_id,
                    joined_at,
                    expires_at,
                    five_hour_reminded_at
                )
                VALUES (?, ?, ?, ?, NULL)
                ON CONFLICT(guild_id, user_id) DO UPDATE SET
                    joined_at  = excluded.joined_at,
                    expires_at = excluded.expires_at,
                    five_hour_reminded_at = NULL
                """,
                (guild_id, user_id, _to_iso(now), _to_iso(expires)),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM pending_verification WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            ).fetchone()
        return dict(row)

    async def remove(self, guild_id: str, user_id: str) -> bool:
        """Delete a member's pending record. Returns True if a row was deleted."""
        async with self._lock:
            cur = self._conn.execute(
                "DELETE FROM pending_verification WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            )
            self._conn.commit()
            return cur.rowcount > 0

    async def get_expired(self) -> list[dict[str, str]]:
        """Return all records whose deadline has passed."""
        threshold = _to_iso(_utc_now())
        async with self._lock:
            rows = self._conn.execute(
                "SELECT guild_id, user_id, joined_at, expires_at "
                "FROM pending_verification WHERE expires_at <= ?",
                (threshold,),
            ).fetchall()
        return [dict(r) for r in rows]

    async def get_pending(self, guild_id: str, user_id: str) -> dict[str, str] | None:
        async with self._lock:
            row = self._conn.execute(
                "SELECT * FROM pending_verification WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            ).fetchone()
        return dict(row) if row else None

    async def list_pending(self, guild_id: str) -> list[dict[str, str]]:
        async with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM pending_verification WHERE guild_id = ? ORDER BY expires_at ASC",
                (guild_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    async def list_due_five_hour_reminders(
        self,
        earliest_expires_at: datetime,
        latest_expires_at: datetime,
    ) -> list[dict[str, str]]:
        async with self._lock:
            rows = self._conn.execute(
                """
                SELECT guild_id, user_id, joined_at, expires_at
                FROM pending_verification
                WHERE five_hour_reminded_at IS NULL
                  AND expires_at >= ?
                  AND expires_at <= ?
                ORDER BY expires_at ASC
                """,
                (_to_iso(earliest_expires_at), _to_iso(latest_expires_at)),
            ).fetchall()
        return [dict(r) for r in rows]

    async def mark_five_hour_reminded(self, guild_id: str, user_id: str, reminder_message_id: int | None = None) -> None:
        async with self._lock:
            if reminder_message_id:
                self._conn.execute(
                    """
                    UPDATE pending_verification
                    SET five_hour_reminded_at = ?, reminder_message_id = ?
                    WHERE guild_id = ? AND user_id = ?
                    """,
                    (_to_iso(_utc_now()), str(reminder_message_id), guild_id, user_id),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE pending_verification
                    SET five_hour_reminded_at = ?
                    WHERE guild_id = ? AND user_id = ?
                    """,
                    (_to_iso(_utc_now()), guild_id, user_id),
                )
            self._conn.commit()

    async def set_awaiting_bct_date(self, guild_id: str, user_id: str, awaiting: bool) -> None:
        async with self._lock:
            self._conn.execute(
                """
                UPDATE pending_verification
                SET awaiting_bct_date = ?
                WHERE guild_id = ? AND user_id = ?
                """,
                (1 if awaiting else 0, guild_id, user_id),
            )
            self._conn.commit()

    async def set_bct_extension_applied(self, guild_id: str, user_id: str, applied: bool) -> None:
        async with self._lock:
            self._conn.execute(
                """
                UPDATE pending_verification
                SET bct_extension_applied = ?
                WHERE guild_id = ? AND user_id = ?
                """,
                (1 if applied else 0, guild_id, user_id),
            )
            self._conn.commit()

    async def get_pending_with_reminder(self, guild_id: str, user_id: str) -> dict[str, str] | None:
        """Get pending record including reminder_message_id, awaiting_bct_date, bct_extension_applied."""
        async with self._lock:
            row = self._conn.execute(
                "SELECT * FROM pending_verification WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            ).fetchone()
        return dict(row) if row else None

    async def extend_timer(self, guild_id: str, user_id: str, additional_hours: int) -> dict[str, str] | None:
        """Extend an existing member's kick deadline by additional hours.
        
        Returns the updated record if found, None otherwise.
        Does not reset joined_at - only pushes expires_at forward.
        """
        async with self._lock:
            row = self._conn.execute(
                "SELECT * FROM pending_verification WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            ).fetchone()
            if not row:
                return None
            
            current_expires = _from_iso(row["expires_at"])
            new_expires = current_expires + timedelta(hours=additional_hours)
            
            self._conn.execute(
                """
                UPDATE pending_verification
                SET expires_at = ?
                WHERE guild_id = ? AND user_id = ?
                """,
                (_to_iso(new_expires), guild_id, user_id),
            )
            self._conn.commit()
            
            row = self._conn.execute(
                "SELECT * FROM pending_verification WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            ).fetchone()
        return dict(row) if row else None

    # ── Exemptions ────────────────────────────────────────────────────────────

    async def add_exemption(
        self,
        guild_id: str,
        user_id: str,
        exempted_by: str,
        reason: str | None,
    ) -> bool:
        """Add an exemption. Returns False if already exempted."""
        async with self._lock:
            existing = self._conn.execute(
                "SELECT id FROM verification_exemptions WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            ).fetchone()
            if existing:
                return False
            self._conn.execute(
                """
                INSERT INTO verification_exemptions (guild_id, user_id, exempted_by, exempted_at, reason)
                VALUES (?, ?, ?, ?, ?)
                """,
                (guild_id, user_id, exempted_by, _to_iso(_utc_now()), reason),
            )
            self._conn.commit()
        return True

    async def remove_exemption(self, guild_id: str, user_id: str) -> bool:
        """Remove an exemption. Returns True if it existed."""
        async with self._lock:
            cur = self._conn.execute(
                "DELETE FROM verification_exemptions WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            )
            self._conn.commit()
            return cur.rowcount > 0

    async def is_exempt(self, guild_id: str, user_id: str) -> bool:
        async with self._lock:
            row = self._conn.execute(
                "SELECT id FROM verification_exemptions WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            ).fetchone()
        return row is not None

    async def list_exemptions(self, guild_id: str) -> list[dict[str, str]]:
        async with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM verification_exemptions WHERE guild_id = ? ORDER BY exempted_at DESC",
                (guild_id,),
            ).fetchall()
        return [dict(r) for r in rows]


# ── System ────────────────────────────────────────────────────────────────────

class UnverifiedKickSystem:
    """Manages the full lifecycle of the unverified auto-kick system."""

    def __init__(self, bot: "SchedulerBot", db: UnverifiedMemberDatabase) -> None:
        self._bot = bot
        self._db = db

    def _get_timeout_hours_for_roles(self, role_ids: set[int]) -> int | None:
        """Return active timeout hours for a role set, or None if not tracked."""
        from .config import SETTINGS

        training_role_id = SETTINGS.training_company_role_id
        if training_role_id and training_role_id in role_ids:
            return _TRAINING_COMPANY_TIMEOUT_HOURS

        unverified_role_id = SETTINGS.unverified_role_id
        if not unverified_role_id or unverified_role_id not in role_ids:
            return None

        return SETTINGS.unverified_timeout_hours

    async def manual_start_timer(
        self,
        member: discord.Member,
        started_by: discord.Member,
    ) -> tuple[dict[str, str] | None, int | None, str | None]:
        """Manually start or refresh a member's verification timer."""
        from .config import SETTINGS

        role_ids = {r.id for r in member.roles if r.id != member.guild.id}
        timeout_hours = self._get_timeout_hours_for_roles(role_ids)
        if timeout_hours is None:
            return None, None, "That member is not currently eligible for verification tracking."

        allowed_roles: set[int] = set()
        if SETTINGS.unverified_role_id:
            allowed_roles.add(SETTINGS.unverified_role_id)
        if SETTINGS.training_company_role_id:
            allowed_roles.add(SETTINGS.training_company_role_id)
            if SETTINGS.verified_service_member_role_id in role_ids:
                # Training Company members may also carry the Verified Service Member role.
                allowed_roles.add(SETTINGS.verified_service_member_role_id)
        if role_ids - allowed_roles:
            return None, None, "That member has additional roles and is not eligible for verification tracking."

        if (
            SETTINGS.unverified_role_id
            and SETTINGS.training_company_role_id
            and SETTINGS.unverified_role_id in role_ids
            and SETTINGS.training_company_role_id in role_ids
        ):
            return None, None, "That member has both verification roles and is not eligible for verification tracking."

        if await self._db.is_exempt(str(member.guild.id), str(member.id)):
            return None, None, "That member is exempt from the verification auto-kick system."

        record = await self._db.add(str(member.guild.id), str(member.id), timeout_hours)
        trigger = f"Manual start command by {started_by.name} ({started_by.id})"
        await self._send_queue_audit_log(member, record, timeout_hours, trigger=trigger)
        return record, timeout_hours, None

    async def manual_remove_timer(
        self,
        member: discord.Member,
        removed_by: discord.Member,
        *,
        reason: str | None = None,
    ) -> bool:
        """Manually remove a member from verification timer tracking."""
        removed = await self._db.remove(str(member.guild.id), str(member.id))
        if not removed:
            return False
        await self._send_timer_removed_audit_log(
            member,
            trigger=f"Manual remove command by {removed_by.name} ({removed_by.id})",
            reason=reason,
        )
        return True

    async def extend_timer(
        self,
        member: discord.Member,
        additional_hours: int,
        *,
        trigger: str,
    ) -> dict[str, str] | None:
        """Extend a member's verification timer by additional hours.
        
        Only works for members who already have a pending verification record
        and currently hold a tracked role (Unverified or Training Company).
        """
        from .config import SETTINGS
        
        tracked_role_ids = {
            role_id
            for role_id in (SETTINGS.unverified_role_id, SETTINGS.training_company_role_id)
            if role_id
        }
        if not tracked_role_ids:
            return None
        
        member_role_ids = {r.id for r in member.roles if r.id != member.guild.id}
        if not (member_role_ids & tracked_role_ids):
            return None
        
        if await self._db.is_exempt(str(member.guild.id), str(member.id)):
            return None
        
        record = await self._db.extend_timer(str(member.guild.id), str(member.id), additional_hours)
        if record is None:
            return None
        
        timeout_hours = self._get_timeout_hours_for_roles(member_role_ids)
        if timeout_hours is None:
            return None
        
        await self._send_queue_audit_log(member, record, timeout_hours, trigger=trigger)
        return record

    async def remove_stale_timers(self, *, trigger: str) -> int:
        """Prune timers for users that no longer have tracked roles."""
        from .config import SETTINGS

        pending_total_removed = 0
        tracked_role_ids = {
            role_id
            for role_id in (SETTINGS.unverified_role_id, SETTINGS.training_company_role_id)
            if role_id
        }
        if not tracked_role_ids:
            return 0

        for guild in self._bot.guilds:
            pending_records = await self._db.list_pending(str(guild.id))
            for record in pending_records:
                member = guild.get_member(int(record["user_id"]))
                if member is None:
                    removed = await self._db.remove(record["guild_id"], record["user_id"])
                    if removed:
                        pending_total_removed += 1
                    continue

                member_role_ids = {r.id for r in member.roles if r.id != guild.id}
                if member_role_ids & tracked_role_ids:
                    continue

                removed = await self._db.remove(record["guild_id"], record["user_id"])
                if not removed:
                    continue
                pending_total_removed += 1
                await self._send_timer_removed_audit_log(
                    member,
                    trigger=trigger,
                    reason="No longer has UNVERIFIED or Training Company role.",
                )

        return pending_total_removed

    # ── Event callbacks ───────────────────────────────────────────────────────

    async def on_member_join(self, member: discord.Member) -> None:
        """Records a fresh-join member if they hold the unverified role.

        Safety guard: skips members who have any roles beyond @everyone and the
        unverified role at join time, since that indicates a pre-existing member
        having the role assigned manually rather than a genuine new joiner.
        """
        from .config import SETTINGS
        unverified_role_id = SETTINGS.unverified_role_id
        training_role_id = SETTINGS.training_company_role_id
        tracked_role_ids = {
            role_id for role_id in (unverified_role_id, training_role_id) if role_id
        }
        if not tracked_role_ids:
            return

        member_role_ids = {r.id for r in member.roles if r.id != member.guild.id}  # exclude @everyone
        if not (member_role_ids & tracked_role_ids):
            return

        # Safety: if they have ANY other roles beyond the verification roles at
        # join time, treat this as manual role assignment and do not record.
        allowed_roles: set[int] = set(tracked_role_ids)
        if training_role_id:
            allowed_roles.add(training_role_id)
            if SETTINGS.verified_service_member_role_id in member_role_ids:
                # Training Company members may also carry the Verified Service Member role.
                allowed_roles.add(SETTINGS.verified_service_member_role_id)
        other_roles = member_role_ids - allowed_roles
        if other_roles:
            LOGGER.debug(
                "Skipping unverified record for %s (%s) — already has %d other role(s) at join.",
                member.name, member.id, len(other_roles),
            )
            return

        # Skip if exempted.
        if await self._db.is_exempt(str(member.guild.id), str(member.id)):
            LOGGER.info(
                "Skipping unverified record for %s (%s) — user is exempted.",
                member.name, member.id,
            )
            return

        timeout_hours = self._get_timeout_hours_for_roles(member_role_ids)
        if timeout_hours is None:
            return
        record = await self._db.add(str(member.guild.id), str(member.id), timeout_hours)
        LOGGER.info(
            "Unverified member queued: %s (%s) in %s — deadline in %dh",
            member.name, member.id, member.guild.name, timeout_hours,
        )

        # Audit log the queue event.
        await self._send_queue_audit_log(member, record, timeout_hours, trigger="Join")

    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        """Track verification role changes and keep deadlines in sync."""
        from .config import SETTINGS
        unverified_role_id = SETTINGS.unverified_role_id
        training_role_id = SETTINGS.training_company_role_id
        tracked_role_ids = {
            role_id for role_id in (unverified_role_id, training_role_id) if role_id
        }
        if not tracked_role_ids:
            return

        before_ids = {r.id for r in before.roles if r.id != before.guild.id}
        after_ids = {r.id for r in after.roles if r.id != after.guild.id}
        added_ids = after_ids - before_ids

        # If all tracked roles are removed, clear pending tracking.
        if (before_ids & tracked_role_ids) and not (after_ids & tracked_role_ids):
            removed = await self._db.remove(str(after.guild.id), str(after.id))
            if removed:
                LOGGER.info(
                    "Verification record cleared (tracked role removed): %s (%s) in %s",
                    after.name, after.id, after.guild.name,
                )
                await self._send_timer_removed_audit_log(
                    after,
                    trigger="Tracked role removed",
                    reason="User no longer has UNVERIFIED or Training Company role.",
                )
            return

        # Only react when relevant verification roles were added.
        relevant_added = unverified_role_id in added_ids or (
            training_role_id and training_role_id in added_ids
        )
        if not relevant_added:
            return

        timeout_hours = self._get_timeout_hours_for_roles(after_ids)
        if timeout_hours is None:
            return

        # Skip if exempted.
        if await self._db.is_exempt(str(after.guild.id), str(after.id)):
            LOGGER.info(
                "Skipping verification queue update for %s (%s) — user is exempted.",
                after.name,
                after.id,
            )
            return

        record = await self._db.add(str(after.guild.id), str(after.id), timeout_hours)
        trigger_parts: list[str] = []
        if unverified_role_id in added_ids:
            trigger_parts.append("Unverified role added")
        if training_role_id and training_role_id in added_ids:
            trigger_parts.append("Training Company role added")
        trigger = ", ".join(trigger_parts) or "Role update"

        LOGGER.info(
            "Verification timer updated: %s (%s) in %s — deadline in %dh (%s)",
            after.name,
            after.id,
            after.guild.name,
            timeout_hours,
            trigger,
        )
        await self._send_queue_audit_log(after, record, timeout_hours, trigger=trigger)

    async def on_member_remove(self, member: discord.Member) -> None:
        """Cleans up the pending record and exemption if the member leaves."""
        from .config import SETTINGS
        if not SETTINGS.unverified_role_id:
            return
        await self._db.remove(str(member.guild.id), str(member.id))
        removed_exempt = await self._db.remove_exemption(str(member.guild.id), str(member.id))
        if removed_exempt:
            LOGGER.info(
                "Verification exemption pruned on leave: %s (%s) in %s",
                member.name, member.id, member.guild.name,
            )

    # ── Background loop ───────────────────────────────────────────────────────

    async def check_expired(self) -> None:
        """Check for expired pending members and kick them. Called by the bot's task loop."""
        from .config import SETTINGS
        tracked_role_ids = {
            role_id
            for role_id in (SETTINGS.unverified_role_id, SETTINGS.training_company_role_id)
            if role_id
        }
        if not tracked_role_ids:
            return

        expired = await self._db.get_expired()
        for record in expired:
            guild = self._bot.get_guild(int(record["guild_id"]))
            if guild is None:
                await self._db.remove(record["guild_id"], record["user_id"])
                continue

            member = guild.get_member(int(record["user_id"]))
            if member is None:
                await self._db.remove(record["guild_id"], record["user_id"])
                continue

            # If somehow they no longer have any tracked role, just clean up.
            member_role_ids = {r.id for r in member.roles if r.id != guild.id}
            if not (member_role_ids & tracked_role_ids):
                await self._db.remove(record["guild_id"], record["user_id"])
                continue

            # Skip if exempted (could have been exempted after the record was created).
            if await self._db.is_exempt(record["guild_id"], record["user_id"]):
                await self._db.remove(record["guild_id"], record["user_id"])
                LOGGER.info(
                    "Skipped kick for exempted member %s (%s) in guild %s",
                    member.name, member.id, guild.name,
                )
                continue

            await self._kick_member(member, record, guild)
    async def send_five_hour_reminders(self) -> None:
        """Send one reminder when a tracked member is around 5 hours from expiry."""
        from .config import SETTINGS

        tracked_role_ids = {
            role_id
            for role_id in (SETTINGS.unverified_role_id, SETTINGS.training_company_role_id)
            if role_id
        }
        if not tracked_role_ids:
            return

        now = _utc_now()
        earliest = now + timedelta(hours=_FIVE_HOUR_REMINDER_MIN_HOURS)
        latest = now + timedelta(hours=_FIVE_HOUR_REMINDER_MAX_HOURS)
        due_records = await self._db.list_due_five_hour_reminders(earliest, latest)
        if not due_records:
            return

        reminder_channel = await _get_audit_channel(self._bot, SETTINGS.training_company_barracks_channel_id)
        if reminder_channel is None:
            LOGGER.warning(
                "Could not resolve Training Company Barracks channel %s for 5-hour reminders.",
                SETTINGS.training_company_barracks_channel_id,
            )
            return

        for record in due_records:
            guild = self._bot.get_guild(int(record["guild_id"]))
            if guild is None:
                continue
            member = guild.get_member(int(record["user_id"]))
            if member is None:
                continue

            # Skip reminders for members that no longer qualify.
            member_role_ids = {r.id for r in member.roles if r.id != guild.id}
            if not (member_role_ids & tracked_role_ids):
                continue
            if await self._db.is_exempt(record["guild_id"], record["user_id"]):
                continue

            expires_at = _from_iso(record["expires_at"])
            expires_at_abs = discord.utils.format_dt(expires_at, style="F")
            expires_at_rel = discord.utils.format_dt(expires_at, style="R")
            has_training_company_role = SETTINGS.training_company_role_id in member_role_ids

            if has_training_company_role:
                action_line = "Complete your verification and BCT requirements before the deadline to avoid automatic removal."
                bct_prompt = (
                    "\n\n**Are you currently waiting on a BCT that is scheduled?** "
                    "If so, please use the **reply feature** to respond to this message with **\"yes\"** "
                    "so that I may assist you with this deadline notice."
                )
            else:
                action_line = "Complete your verification before the deadline to avoid automatic removal."
                bct_prompt = ""

            container = cast(
                discord.ui.Container[Any],
                discord.ui.Container(accent_colour=0xF39C12),
            )
            container.add_item(discord.ui.TextDisplay("## ⏰ 5-Hour Verification Reminder"))
            container.add_item(discord.ui.Separator())
            container.add_item(discord.ui.TextDisplay(
                f"{member.mention}, you have about **5 hours** remaining.\n\n"
                f"{action_line}\n"
                f"**Deadline:** {expires_at_abs} ({expires_at_rel})"
                f"{bct_prompt}"
            ))
            container.add_item(discord.ui.Separator())
            container.add_item(discord.ui.TextDisplay(
                "-# If you believe this is an error, contact server staff immediately."
            ))
            view = discord.ui.LayoutView()
            view.add_item(container)

            try:
                sent_message = await reminder_channel.send(view=view)
                await self._db.mark_five_hour_reminded(
                    record["guild_id"], 
                    record["user_id"], 
                    reminder_message_id=sent_message.id
                )
                
                # Track reminder message for BCT reply flow (Training Company only)
                if has_training_company_role:
                    from .storage import utc_now
                    self._bot._awaiting_bct_yes[sent_message.id] = (member.id, utc_now())
                    
            except discord.HTTPException as exc:
                LOGGER.warning(
                    "Failed to send 5-hour reminder for %s (%s): %s",
                    member.name,
                    member.id,
                    exc,
                )
                continue

    # ── Internal helpers ──────────────────────────────────────────────────────

    async def _kick_member(
        self,
        member: discord.Member,
        record: dict[str, str],
        guild: discord.Guild,
    ) -> None:
        joined_dt = _from_iso(record["joined_at"])
        expired_dt = _from_iso(record["expires_at"])
        timeout_hours = max(1, int(round((expired_dt - joined_dt).total_seconds() / 3600)))
        joined_ts = discord.utils.format_dt(joined_dt, style="F")
        expired_ts = discord.utils.format_dt(expired_dt, style="F")

        # 1. DM the member — v2 component message.
        await self._send_kick_dm(member, guild, timeout_hours, joined_ts, expired_ts)

        # 2. Kick.
        try:
            await member.kick(reason=f"Failed to complete verification within {timeout_hours} hour(s).")
            LOGGER.info("Kicked unverified member %s (%s) from %s", member.name, member.id, guild.name)
        except discord.HTTPException as exc:
            LOGGER.warning("Failed to kick %s (%s): %s", member.name, member.id, exc)
            await self._db.remove(record["guild_id"], record["user_id"])
            return

        # 3. Remove DB record.
        await self._db.remove(record["guild_id"], record["user_id"])

        # 4. Audit log — v2 component message.
        await self._send_kick_audit_log(member, guild, timeout_hours, joined_ts, expired_ts)

    async def _send_queue_audit_log(
        self,
        member: discord.Member,
        record: dict[str, str],
        timeout_hours: int,
        *,
        trigger: str,
    ) -> None:
        from .config import SETTINGS
        channel_id = SETTINGS.audit_log_channel_id
        if not channel_id:
            return
        ch = await _get_audit_channel(self._bot, channel_id)
        if ch is None:
            return

        joined_ts  = discord.utils.format_dt(_from_iso(record["joined_at"]), style="F")
        expires_ts = discord.utils.format_dt(_from_iso(record["expires_at"]), style="F")
        expires_rel = discord.utils.format_dt(_from_iso(record["expires_at"]), style="R")
        now_ts = discord.utils.format_dt(_utc_now(), style="F")

        # Distinguish between Training Company (14 days) and regular Unverified (24 hours)
        is_training_company = timeout_hours == _TRAINING_COMPANY_TIMEOUT_HOURS
        if is_training_company:
            accent_colour = 0x9B59B6  # Purple for Training Company
            heading_emoji = "🔷"
            heading_text = "Training Company Verification Timer Set"
        else:
            accent_colour = 0x3498DB  # Blue for Unverified
            heading_emoji = "⏱️"
            heading_text = "Unverified Verification Timer Set"

        container = cast(
            discord.ui.Container[Any],
            discord.ui.Container(accent_colour=accent_colour),
        )
        container.add_item(discord.ui.TextDisplay(f"## {heading_emoji} {heading_text}"))
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(
            f"**User:** {member.mention} (`{member.id}`)\n"
            f"**Username:** {member.name}\n"
            f"**Server:** {member.guild.name} (`{member.guild.id}`)\n"
            f"**Trigger:** {trigger}\n"
            f"**Joined:** {joined_ts}\n"
            f"**Time limit:** {timeout_hours} hour(s)\n"
            f"**Auto-kick deadline:** {expires_ts} ({expires_rel})"
        ))
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(
            "-# They will be automatically kicked if still unverified by the deadline."
        ))
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(f"-# {now_ts}"))
        view = discord.ui.LayoutView()
        view.add_item(container)
        try:
            await ch.send(view=view)
        except discord.HTTPException as exc:
            LOGGER.warning("Failed to send join audit log: %s", exc)

    async def _send_kick_dm(
        self,
        member: discord.Member,
        guild: discord.Guild,
        timeout_hours: int,
        joined_ts: str,
        expired_ts: str,
    ) -> None:
        container = cast(
            discord.ui.Container[Any],
            discord.ui.Container(accent_colour=0xE74C3C),
        )
        container.add_item(discord.ui.TextDisplay("## ⏳ Verification Timeout"))
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(
            f"You have been **kicked** from **{guild.name}** because you did not complete "
            f"verification within the required time.\n\n"
            f"**Server:** {guild.name}\n"
            f"**Joined:** {joined_ts}\n"
            f"**Deadline passed:** {expired_ts}\n"
            f"**Time allowed:** {timeout_hours} hour(s)"
        ))
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(
            "If you believe this was a mistake, please contact server staff to arrange re-entry."
        ))
        view = discord.ui.LayoutView()
        view.add_item(container)
        try:
            await member.send(view=view)
        except discord.HTTPException:
            LOGGER.debug("Could not DM %s (%s) before kick.", member.name, member.id)

    async def _send_kick_audit_log(
        self,
        member: discord.Member,
        guild: discord.Guild,
        timeout_hours: int,
        joined_ts: str,
        expired_ts: str,
    ) -> None:
        from .config import SETTINGS
        channel_id = SETTINGS.audit_log_channel_id
        if not channel_id:
            return
        ch = await _get_audit_channel(self._bot, channel_id)
        if ch is None:
            return

        now_ts = discord.utils.format_dt(_utc_now(), style="F")
        container = cast(
            discord.ui.Container[Any],
            discord.ui.Container(accent_colour=0xE74C3C),
        )
        container.add_item(discord.ui.TextDisplay("## 🚷 Unverified Member Kicked"))
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(
            f"**User:** {member.mention} (`{member.id}`)\n"
            f"**Username:** {member.name}\n"
            f"**Server:** {guild.name} (`{guild.id}`)\n"
            f"**Joined:** {joined_ts}\n"
            f"**Deadline:** {expired_ts}\n"
            f"**Time allowed:** {timeout_hours} hour(s)\n"
            f"**Action:** Kicked — failed to complete verification in time"
        ))
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(f"-# {now_ts}"))
        view = discord.ui.LayoutView()
        view.add_item(container)
        try:
            await ch.send(view=view)
        except discord.HTTPException as exc:
            LOGGER.warning("Failed to send kick audit log: %s", exc)

    async def send_exempt_audit_log(
        self,
        target: discord.User | discord.Member,
        guild: discord.Guild,
        exempted_by: discord.Member,
        reason: str | None,
        *,
        removed: bool = False,
    ) -> None:
        from .config import SETTINGS
        channel_id = SETTINGS.audit_log_channel_id
        if not channel_id:
            return
        ch = await _get_audit_channel(self._bot, channel_id)
        if ch is None:
            return

        now_ts = discord.utils.format_dt(_utc_now(), style="F")
        if removed:
            accent = 0x95A5A6
            heading = "## 🔓 Verification Exemption Removed"
            action_line = "**Action:** Exemption removed — user will be subject to auto-kick on next unverified join"
        else:
            accent = 0x2ECC71
            heading = "## ✅ Verification Exemption Granted"
            action_line = "**Action:** User exempted from auto-kick"

        container = cast(
            discord.ui.Container[Any],
            discord.ui.Container(accent_colour=accent),
        )
        container.add_item(discord.ui.TextDisplay(heading))
        container.add_item(discord.ui.Separator())
        body = (
            f"**User:** {target.mention} (`{target.id}`)\n"
            f"**Username:** {target.name}\n"
            f"**Server:** {guild.name} (`{guild.id}`)\n"
            f"**Performed by:** {exempted_by.mention} (`{exempted_by.id}`)\n"
            + (f"**Reason:** {reason}\n" if reason else "")
            + action_line
        )
        container.add_item(discord.ui.TextDisplay(body))
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(f"-# {now_ts}"))
        view = discord.ui.LayoutView()
        view.add_item(container)
        try:
            await ch.send(view=view)
        except discord.HTTPException as exc:
            LOGGER.warning("Failed to send exemption audit log: %s", exc)

    async def _send_timer_removed_audit_log(
        self,
        member: discord.Member,
        *,
        trigger: str,
        reason: str | None = None,
    ) -> None:
        from .config import SETTINGS

        channel_id = SETTINGS.audit_log_channel_id
        if not channel_id:
            return
        ch = await _get_audit_channel(self._bot, channel_id)
        if ch is None:
            return

        now_ts = discord.utils.format_dt(_utc_now(), style="F")
        container = cast(
            discord.ui.Container[Any],
            discord.ui.Container(accent_colour=0x95A5A6),
        )
        container.add_item(discord.ui.TextDisplay("## 🧹 Onboarding Timer Removed"))
        container.add_item(discord.ui.Separator())
        body = (
            f"**User:** {member.mention} (`{member.id}`)\n"
            f"**Username:** {member.name}\n"
            f"**Server:** {member.guild.name} (`{member.guild.id}`)\n"
            f"**Trigger:** {trigger}\n"
            + (f"**Reason:** {reason}\n" if reason else "")
            + "**Action:** Removed from onboarding timer list"
        )
        container.add_item(discord.ui.TextDisplay(body))
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(f"-# {now_ts}"))
        view = discord.ui.LayoutView()
        view.add_item(container)
        try:
            await ch.send(view=view)
        except discord.HTTPException as exc:
            LOGGER.warning("Failed to send timer removal audit log: %s", exc)
