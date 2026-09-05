"""Leave of Absence (LOA) System.

Tracks which members are on LOA in a SQLite database.  Staff with
Manage Server permission can add/remove members.  When an LOA end date
passes the background loop fires an audit-log message and removes the
entry automatically.

Slash commands registered:
  /loa add  <user> <start_date> <end_date> <reason>
  /loa remove <user>
  /loa list

All messages use Components v2 LayoutView — no `content=` field alongside
LayoutView sends.
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
from datetime import date, datetime, timezone
from typing import TYPE_CHECKING, Any, cast

import discord
from discord import app_commands

from .error_reporting import report_command_error, report_interaction_error

if TYPE_CHECKING:
    from .bot_app import SchedulerBot

LOGGER = logging.getLogger("event_scheduler.loa")


# ── Helpers ───────────────────────────────────────────────────────────────────

def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _to_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _from_iso(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(timezone.utc)


def _parse_date(value: str) -> date:
    """Parse DD/MM/YYYY or DD-MM-YYYY into a ``date`` object."""
    raw = value.strip()
    for fmt in ("%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    raise ValueError("Invalid LOA date format")


def _format_date(d: date) -> str:
    """Format a calendar date as DD/MM/YYYY."""
    return d.strftime("%d/%m/%Y")


def _date_to_dt(d: date) -> datetime:
    """Convert a calendar date to UTC midnight for Discord timestamp formatting."""
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)


async def _get_audit_channel(
    bot: "SchedulerBot", channel_id: int
) -> discord.TextChannel | None:
    ch = bot.get_channel(channel_id)
    if not isinstance(ch, discord.TextChannel):
        try:
            ch = await bot.fetch_channel(channel_id)
        except (discord.HTTPException, discord.NotFound):
            return None
    return ch if isinstance(ch, discord.TextChannel) else None


async def _get_guild_role(guild: discord.Guild, role_id: int) -> discord.Role | None:
    role = guild.get_role(role_id)
    if role is not None:
        return role
    try:
        return await guild.fetch_role(role_id)
    except (discord.Forbidden, discord.HTTPException, discord.NotFound):
        return None


async def _get_guild_member(guild: discord.Guild, user_id: int) -> discord.Member | None:
    member = guild.get_member(user_id)
    if member is not None:
        return member
    try:
        return await guild.fetch_member(user_id)
    except (discord.Forbidden, discord.HTTPException, discord.NotFound):
        return None


async def _send_bot_command_log(bot: "SchedulerBot", message: str) -> None:
    from .config import SETTINGS

    channel_id = SETTINGS.bot_command_channel_id
    if not channel_id:
        return
    ch = await _get_audit_channel(bot, channel_id)
    if ch is None:
        return
    try:
        await ch.send(message)
    except discord.HTTPException as exc:
        LOGGER.warning("Failed to send bot command channel log: %s", exc)


# ── Database ──────────────────────────────────────────────────────────────────

class LoaDatabase:
    """SQLite-backed store for LOA entries."""

    def __init__(self, path: str) -> None:
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._lock = asyncio.Lock()

    async def setup(self) -> None:
        async with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS loa_entries (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id      TEXT NOT NULL,
                    user_id       TEXT NOT NULL,
                    user_name     TEXT NOT NULL,
                    start_date    TEXT NOT NULL,
                    end_date      TEXT NOT NULL,
                    reason        TEXT NOT NULL,
                    added_by_id   TEXT NOT NULL,
                    added_by_name TEXT NOT NULL,
                    added_at      TEXT NOT NULL,
                    UNIQUE(guild_id, user_id)
                );
                CREATE INDEX IF NOT EXISTS idx_loa_end_date
                    ON loa_entries(end_date);
                """
            )
            self._conn.commit()

    async def close(self) -> None:
        async with self._lock:
            self._conn.close()

    async def add(
        self,
        *,
        guild_id: str,
        user_id: str,
        user_name: str,
        start_date: str,
        end_date: str,
        reason: str,
        added_by_id: str,
        added_by_name: str,
    ) -> dict[str, Any]:
        """Insert or replace an LOA entry.  Returns the stored record."""
        now = _to_iso(_utc_now())
        async with self._lock:
            self._conn.execute(
                """
                INSERT INTO loa_entries
                    (guild_id, user_id, user_name, start_date, end_date, reason,
                     added_by_id, added_by_name, added_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(guild_id, user_id) DO UPDATE SET
                    user_name     = excluded.user_name,
                    start_date    = excluded.start_date,
                    end_date      = excluded.end_date,
                    reason        = excluded.reason,
                    added_by_id   = excluded.added_by_id,
                    added_by_name = excluded.added_by_name,
                    added_at      = excluded.added_at
                """,
                (
                    guild_id, user_id, user_name, start_date, end_date, reason,
                    added_by_id, added_by_name, now,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM loa_entries WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            ).fetchone()
        return dict(row)

    async def remove(self, guild_id: str, user_id: str) -> bool:
        """Delete an LOA entry.  Returns True if a row was deleted."""
        async with self._lock:
            cur = self._conn.execute(
                "DELETE FROM loa_entries WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            )
            self._conn.commit()
            return cur.rowcount > 0

    async def list_active(self, guild_id: str) -> list[dict[str, Any]]:
        """Return all LOA entries for a guild, ordered by soonest end date."""
        async with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM loa_entries WHERE guild_id = ? ORDER BY end_date ASC",
                (guild_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    async def get_expired(self) -> list[dict[str, Any]]:
        """Return entries whose end_date is strictly before today (UTC)."""
        today = date.today().isoformat()
        async with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM loa_entries WHERE end_date < ?",
                (today,),
            ).fetchall()
        return [dict(r) for r in rows]

    async def update_end_date(self, guild_id: str, user_id: str, new_end_date: str) -> bool:
        """Update only the end_date for an existing LOA entry.  Returns True if a row was changed."""
        async with self._lock:
            cur = self._conn.execute(
                "UPDATE loa_entries SET end_date = ? WHERE guild_id = ? AND user_id = ?",
                (new_end_date, guild_id, user_id),
            )
            self._conn.commit()
            return cur.rowcount > 0


# ── System ────────────────────────────────────────────────────────────────────

class LoaSystem:
    """Manages the LOA expiry check loop and audit-log notifications."""

    def __init__(self, bot: "SchedulerBot", db: LoaDatabase) -> None:
        self._bot = bot
        self._db = db

    async def check_expired(self) -> None:
        """Called by the background loop.  Fires audit logs for ended LOAs."""
        expired = await self._db.get_expired()
        for record in expired:
            guild = self._bot.get_guild(int(record["guild_id"]))
            guild_name = guild.name if guild else f"Guild {record['guild_id']}"

            role_removed = False
            if guild is not None:
                role_removed = await self._remove_loa_role(guild, int(record["user_id"]))

            await self._send_loa_ended_audit_log(record, guild_name)
            await self._send_loa_ended_bot_command_notice(record, guild_name, role_removed)
            await self._db.remove(record["guild_id"], record["user_id"])
            LOGGER.info(
                "LOA ended for %s (%s) in guild %s — removed from list.",
                record["user_name"], record["user_id"], record["guild_id"],
            )

    async def _remove_loa_role(self, guild: discord.Guild, user_id: int) -> bool:
        from .config import SETTINGS

        member = await _get_guild_member(guild, user_id)
        if member is None:
            return False

        role = await _get_guild_role(guild, SETTINGS.loa_role_id)
        if role is None or role not in member.roles:
            return False

        try:
            await member.remove_roles(role, reason="LOA ended automatically")
            return True
        except (discord.Forbidden, discord.HTTPException) as exc:
            LOGGER.warning("Failed to remove LOA role for %s in guild %s: %s", user_id, guild.id, exc)
            return False

    async def _send_loa_ended_bot_command_notice(
        self,
        record: dict[str, Any],
        guild_name: str,
        role_removed: bool,
    ) -> None:
        role_status = "LOA role removed." if role_removed else "Could not remove LOA role automatically."
        message = (
            f"<@{record['user_id']}> your LOA has ended in **{guild_name}**.\n"
            f"Start: {_format_date(date.fromisoformat(record['start_date']))} | "
            f"End: {_format_date(date.fromisoformat(record['end_date']))}\n"
            f"{role_status}"
        )
        await _send_bot_command_log(self._bot, message)

    async def _send_loa_ended_audit_log(
        self,
        record: dict[str, Any],
        guild_name: str,
    ) -> None:
        from .config import SETTINGS

        channel_id = SETTINGS.audit_log_channel_id
        if not channel_id:
            return
        ch = await _get_audit_channel(self._bot, channel_id)
        if ch is None:
            return

        start_dt = _date_to_dt(date.fromisoformat(record["start_date"]))
        end_dt = _date_to_dt(date.fromisoformat(record["end_date"]))
        added_dt = _from_iso(record["added_at"])
        now_ts = discord.utils.format_dt(_utc_now(), style="F")

        container = cast(
            discord.ui.Container[Any],
            discord.ui.Container(accent_colour=0x2ECC71),
        )
        container.add_item(discord.ui.TextDisplay("## ✅ LOA Ended"))
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(
            f"**User:** <@{record['user_id']}> (`{record['user_id']}`)\n"
            f"**Username:** {record['user_name']}\n"
            f"**Server:** {guild_name}\n"
            f"**LOA Start:** {_format_date(start_dt.date())}\n"
            f"**LOA End:** {_format_date(end_dt.date())}\n"
            f"**Reason:** {record['reason']}\n"
            f"**Added by:** <@{record['added_by_id']}> on {discord.utils.format_dt(added_dt, style='F')}"
        ))
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(
            "-# Their LOA period has ended. They are no longer on LOA."
        ))
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(f"-# {now_ts}"))
        view = discord.ui.LayoutView()
        view.add_item(container)
        try:
            await ch.send(view=view)
        except discord.HTTPException as exc:
            LOGGER.warning("Failed to send LOA ended audit log: %s", exc)


# ── Auth helper ──────────────────────────────────────────────────────────────

def _is_loa_authorized(interaction: discord.Interaction) -> bool:
    """Return True if the interaction user may manage LOA entries."""
    if isinstance(interaction.user, discord.Member):
        return interaction.user.guild_permissions.manage_guild
    return False


# ── LOA List interactive view ─────────────────────────────────────────────────

def _build_loa_list_text(entries: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for e in entries:
        start_dt = _date_to_dt(date.fromisoformat(e["start_date"]))
        end_dt = _date_to_dt(date.fromisoformat(e["end_date"]))
        start_ts = _format_date(start_dt.date())
        end_ts = _format_date(end_dt.date())
        end_rel = discord.utils.format_dt(end_dt, style="R")
        lines.append(
            f"**<@{e['user_id']}>** — {start_ts} → {end_ts} ({end_rel})\n"
            f"Reason: {e['reason']}\n"
            f"-# Added by <@{e['added_by_id']}>"
        )
    body = "\n\n".join(lines)
    return body if len(body) <= 3800 else body[:3797] + "..."


class LoaExtendModal(discord.ui.Modal, title="Extend LOA End Date"):  # type: ignore[call-arg]
    def __init__(self, *, view: "LoaListView", entry: dict[str, Any]) -> None:
        super().__init__()
        self._loa_view = view
        self._entry = entry
        current_end = date.fromisoformat(entry["end_date"])
        self._new_end_date_input = discord.ui.TextInput(
            label="New End Date (DD/MM/YYYY)",
            placeholder="e.g. 15/05/2026 or 15-05-2026",
            required=True,
            max_length=10,
            style=discord.TextStyle.short,
            default=_format_date(current_end),
        )
        self.add_item(self._new_end_date_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("Must be used in a server.", ephemeral=True)
            return

        raw = self._new_end_date_input.value.strip()
        try:
            new_ed = _parse_date(raw)
        except ValueError:
            await interaction.response.send_message(
                "Invalid date format. Use `DD/MM/YYYY` or `DD-MM-YYYY` (e.g. `15/05/2026`).",
                ephemeral=True,
            )
            return

        old_end = date.fromisoformat(self._entry["end_date"])
        if new_ed <= old_end:
            await interaction.response.send_message(
                f"New end date must be after the current end date (`{_format_date(old_end)}`).",
                ephemeral=True,
            )
            return

        await self._loa_view._db.update_end_date(
            guild_id=str(interaction.guild.id),
            user_id=self._entry["user_id"],
            new_end_date=new_ed.isoformat(),
        )

        await interaction.response.defer(ephemeral=True)

        # Post audit log.
        from .config import SETTINGS
        now_ts = discord.utils.format_dt(_utc_now(), style="F")
        old_end_dt = _date_to_dt(old_end)
        new_end_dt = _date_to_dt(new_ed)
        channel_id = SETTINGS.audit_log_channel_id
        if channel_id:
            ch = await _get_audit_channel(self._loa_view._bot, channel_id)
            if ch is not None:
                container = cast(
                    discord.ui.Container[Any],
                    discord.ui.Container(accent_colour=0x9B59B6),
                )
                container.add_item(discord.ui.TextDisplay("## 🗓️ LOA Extended"))
                container.add_item(discord.ui.Separator())
                container.add_item(discord.ui.TextDisplay(
                    f"**User:** <@{self._entry['user_id']}> (`{self._entry['user_id']}`)\n"
                    f"**Username:** {self._entry['user_name']}\n"
                    f"**Previous End Date:** {_format_date(old_end_dt.date())}\n"
                    f"**New End Date:** {_format_date(new_end_dt.date())}\n"
                    f"**Extended by:** {interaction.user.mention}"
                ))
                container.add_item(discord.ui.Separator())
                container.add_item(discord.ui.TextDisplay(f"-# {now_ts}"))
                audit_view = discord.ui.LayoutView()
                audit_view.add_item(container)
                try:
                    await ch.send(view=audit_view)
                except discord.HTTPException as exc:
                    LOGGER.warning("Failed to send LOA extend audit log: %s", exc)

        # Refresh the list message.
        new_entries = await self._loa_view._db.list_active(str(interaction.guild.id))
        self._loa_view._entries = new_entries
        self._loa_view._selected_user_id = None
        self._loa_view.rebuild_items()
        if self._loa_view._message is not None:
            try:
                await self._loa_view._message.edit(content=None, embed=None, view=self._loa_view)
            except discord.HTTPException as exc:
                LOGGER.warning("Failed to refresh LOA list after extend: %s", exc)

        new_end_ts = _format_date(new_end_dt.date())
        await interaction.followup.send(
            f"✅ LOA for <@{self._entry['user_id']}> has been extended to {new_end_ts}.",
            ephemeral=True,
        )


class LoaMemberSelect(discord.ui.Select["LoaListView"]):
    def __init__(self, entries: list[dict[str, Any]], selected_user_id: str | None) -> None:
        options = [
            discord.SelectOption(
                label=e["user_name"][:100],
                value=e["user_id"],
                description=f"Ends {_format_date(date.fromisoformat(e['end_date']))}",
                default=(e["user_id"] == selected_user_id),
            )
            for e in entries[:25]
        ]
        super().__init__(
            placeholder="Select a member to extend their LOA…",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        self.view._selected_user_id = self.values[0]
        self.view.rebuild_items()
        await interaction.response.edit_message(view=self.view)


class LoaExtendButton(discord.ui.Button["LoaListView"]):
    def __init__(self, *, disabled: bool) -> None:
        super().__init__(
            label="Extend LOA",
            style=discord.ButtonStyle.primary,
            disabled=disabled,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        if not _is_loa_authorized(interaction):
            await interaction.response.send_message(
                "You need Manage Server permission to do this.",
                ephemeral=True,
            )
            return
        selected = next(
            (e for e in self.view._entries if e["user_id"] == self.view._selected_user_id),
            None,
        )
        if selected is None:
            await interaction.response.send_message(
                "Selected member not found in the LOA list.", ephemeral=True
            )
            return
        await interaction.response.send_modal(LoaExtendModal(view=self.view, entry=selected))


class LoaListView(discord.ui.LayoutView):
    """Components v2 view for the LOA list with optional extend controls."""

    def __init__(
        self,
        *,
        bot: "SchedulerBot",
        db: LoaDatabase,
        entries: list[dict[str, Any]],
        guild_id: str,
        can_extend: bool,
    ) -> None:
        super().__init__(timeout=300)
        self._bot = bot
        self._db = db
        self._entries = entries
        self._guild_id = guild_id
        self._can_extend = can_extend
        self._selected_user_id: str | None = None
        self._message: discord.Message | None = None
        self.rebuild_items()

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await report_interaction_error(interaction, error, logger=LOGGER, scope="loa-list", item=item)

    def rebuild_items(self) -> None:
        self.clear_items()
        now_ts = discord.utils.format_dt(_utc_now(), style="F")

        container = cast(
            discord.ui.Container[Any],
            discord.ui.Container(accent_colour=0x3498DB),
        )
        container.add_item(discord.ui.TextDisplay(f"## 📋 Active LOA List ({len(self._entries)})"))
        container.add_item(discord.ui.Separator())
        if self._entries:
            container.add_item(discord.ui.TextDisplay(_build_loa_list_text(self._entries)))
        else:
            container.add_item(discord.ui.TextDisplay("No members are currently on LOA."))
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(f"-# {now_ts}"))

        if self._can_extend and self._entries:
            select_row = cast(discord.ui.ActionRow[Any], discord.ui.ActionRow())
            select_row.add_item(LoaMemberSelect(self._entries, self._selected_user_id))
            container.add_item(select_row)

            extend_row = cast(discord.ui.ActionRow[Any], discord.ui.ActionRow())
            extend_row.add_item(LoaExtendButton(disabled=(self._selected_user_id is None)))
            container.add_item(extend_row)

        self.add_item(container)

        # Propagate _view reference through nested container/action-row hierarchy.
        for _nested in self.walk_children():
            setattr(_nested, "_view", self)


# ── Command registration ──────────────────────────────────────────────────────

def register_loa_commands(bot: "SchedulerBot", db: LoaDatabase) -> None:
    """Register the /loa command group on the bot's app command tree."""
    loa_group = app_commands.Group(name="loa", description="Leave of Absence management.")

    @loa_group.command(name="manage", description="Add, remove, or list LOA entries.")
    @app_commands.describe(
        action="Whether to add or remove the member",
        user="The member to add or remove.",
        start_date="LOA start date in DD/MM/YYYY or DD-MM-YYYY format (required for add).",
        end_date="LOA end date in DD/MM/YYYY or DD-MM-YYYY format (required for add).",
        reason="Reason for the LOA (required for add).",
    )
    @app_commands.choices(action=[
        app_commands.Choice(name="Add", value="add"),
        app_commands.Choice(name="Remove", value="remove"),
        app_commands.Choice(name="List", value="list"),
    ])
    async def loa_manage(
        interaction: discord.Interaction,
        action: app_commands.Choice[str],
        user: discord.Member | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        reason: str | None = None,
    ) -> None:
        if not _is_loa_authorized(interaction):
            await interaction.response.send_message(
                "You need Manage Server permission to use this.",
                ephemeral=True,
            )
            return
        if interaction.guild is None:
            await interaction.response.send_message(
                "This command must be used in a server.", ephemeral=True
            )
            return

        if action.value == "list":
            await interaction.response.defer(ephemeral=True)

            entries = await db.list_active(str(interaction.guild.id))

            view = LoaListView(
                bot=bot,
                db=db,
                entries=entries,
                guild_id=str(interaction.guild.id),
                can_extend=_is_loa_authorized(interaction),
            )
            sent = await interaction.followup.send(view=cast(Any, view), ephemeral=True, wait=True)
            if isinstance(sent, discord.Message):
                view._message = sent
            return

        if action.value == "add":
            if user is None:
                await interaction.response.send_message(
                    "A user is required when adding to LOA.", ephemeral=True
                )
                return
            if start_date is None or end_date is None or reason is None:
                await interaction.response.send_message(
                    "start_date, end_date, and reason are required when adding to LOA.", ephemeral=True
                )
                return

            try:
                sd = _parse_date(start_date)
                ed = _parse_date(end_date)
            except ValueError as exc:
                await report_command_error(interaction, exc, logger=LOGGER, scope="loa manage")
                await interaction.response.send_message(
                    "An error occurred and has been logged for review. "
                    "If this keeps happening, please report this to my Developers.",
                    ephemeral=True,
                )
                return

            if ed < sd:
                await interaction.response.send_message(
                    "End date must be on or after start date.", ephemeral=True
                )
                return

            await interaction.response.defer(ephemeral=True)

            record = await db.add(
                guild_id=str(interaction.guild.id),
                user_id=str(user.id),
                user_name=user.name,
                start_date=sd.isoformat(),
                end_date=ed.isoformat(),
                reason=reason.strip(),
                added_by_id=str(interaction.user.id),
                added_by_name=interaction.user.name,
            )

            loa_role_added = False
            from .config import SETTINGS

            loa_role = await _get_guild_role(interaction.guild, SETTINGS.loa_role_id)
            if loa_role is not None and loa_role not in user.roles:
                try:
                    await user.add_roles(loa_role, reason="LOA added")
                    loa_role_added = True
                except (discord.Forbidden, discord.HTTPException) as exc:
                    LOGGER.warning("Failed to add LOA role for %s in guild %s: %s", user.id, interaction.guild.id, exc)
            elif loa_role is not None and loa_role in user.roles:
                loa_role_added = True

            start_dt = _date_to_dt(sd)
            end_dt = _date_to_dt(ed)
            start_ts = _format_date(sd)
            end_ts = _format_date(ed)
            end_rel = discord.utils.format_dt(end_dt, style="R")
            now_ts = discord.utils.format_dt(_utc_now(), style="F")

            channel_id = SETTINGS.audit_log_channel_id
            if channel_id:
                ch = await _get_audit_channel(bot, channel_id)
                if ch is not None:
                    container = cast(
                        discord.ui.Container[Any],
                        discord.ui.Container(accent_colour=0xF0A500),
                    )
                    container.add_item(discord.ui.TextDisplay("## 🏖️ LOA Added"))
                    container.add_item(discord.ui.Separator())
                    container.add_item(discord.ui.TextDisplay(
                        f"**User:** {user.mention} (`{user.id}`)\n"
                        f"**Username:** {user.name}\n"
                        f"**Start Date:** {start_ts}\n"
                        f"**End Date:** {end_ts} ({end_rel})\n"
                        f"**Reason:** {record['reason']}\n"
                        f"**Added by:** {interaction.user.mention}"
                    ))
                    container.add_item(discord.ui.Separator())
                    container.add_item(discord.ui.TextDisplay(f"-# {now_ts}"))
                    audit_view = discord.ui.LayoutView()
                    audit_view.add_item(container)
                    try:
                        await ch.send(view=audit_view)
                    except discord.HTTPException as exc:
                        LOGGER.warning("Failed to send LOA add audit log: %s", exc)

            role_status = "LOA role assigned." if loa_role_added else "Could not assign LOA role automatically."
            await _send_bot_command_log(
                bot,
                (
                    f"📌 LOA Added for {user.mention} (`{user.id}`)\n"
                    f"Start: {start_ts} | End: {end_ts} ({end_rel})\n"
                    f"Reason: {record['reason']}\n"
                    f"Added by: {interaction.user.mention}\n"
                    f"{role_status}"
                ),
            )

            await interaction.followup.send(
                f"✅ {user.mention} has been added to the LOA list.\n"
                f"**Dates:** {start_ts} → {end_ts} ({end_rel})\n"
                f"**Reason:** {record['reason']}\n"
                f"**Role:** {role_status}",
                ephemeral=True,
            )

        else:  # action.value == "remove"
            if user is None:
                await interaction.response.send_message(
                    "A user is required when removing from LOA.", ephemeral=True
                )
                return
            removed = await db.remove(str(interaction.guild.id), str(user.id))
            if not removed:
                await interaction.response.send_message(
                    f"{user.mention} is not currently on the LOA list.", ephemeral=True
                )
                return

            from .config import SETTINGS

            now_ts = discord.utils.format_dt(_utc_now(), style="F")
            channel_id = SETTINGS.audit_log_channel_id
            if channel_id:
                ch = await _get_audit_channel(bot, channel_id)
                if ch is not None:
                    container = cast(
                        discord.ui.Container[Any],
                        discord.ui.Container(accent_colour=0xE74C3C),
                    )
                    container.add_item(discord.ui.TextDisplay("## 🔄 LOA Removed Early"))
                    container.add_item(discord.ui.Separator())
                    container.add_item(discord.ui.TextDisplay(
                        f"**User:** {user.mention} (`{user.id}`)\n"
                        f"**Removed by:** {interaction.user.mention}"
                    ))
                    container.add_item(discord.ui.Separator())
                    container.add_item(discord.ui.TextDisplay(f"-# {now_ts}"))
                    audit_view = discord.ui.LayoutView()
                    audit_view.add_item(container)
                    try:
                        await ch.send(view=audit_view)
                    except discord.HTTPException as exc:
                        LOGGER.warning("Failed to send LOA remove audit log: %s", exc)

            await interaction.response.send_message(
                f"✅ {user.mention} has been removed from the LOA list.", ephemeral=True
            )

    bot.tree.add_command(loa_group)
    LOGGER.info("LOA commands registered.")
