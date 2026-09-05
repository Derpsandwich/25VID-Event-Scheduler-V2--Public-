# pyright: reportUnusedFunction=false

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import random
import re
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Final, TypedDict, cast
from zoneinfo import ZoneInfo
from collections.abc import Mapping

import discord
from discord import app_commands
from discord.ext import commands, tasks

from .config import SETTINGS
from .constants import DEFAULT_REMINDERS, EMBED_COLORS, EVENT_BUTTON_PREFIX, EVENT_SELECT_PREFIX, EVENT_WITHDRAW_PREFIX, MAX_CONCLUDED_EVENTS, MAX_DESCRIPTION_LENGTH, MAX_PARTICIPANTS_LIMIT, MAX_TEMPLATE_OPTIONS, MAX_TITLE_LENGTH, STATUS_CANCELLED, STATUS_CLOSED, STATUS_COMPLETED, STATUS_OPEN
from .blacklist import BlacklistDatabase, BlacklistListView
from .embeds import build_event_embed, build_reminder_embed, build_stats_csv, build_stats_embed, build_summary_embed
from .error_reporting import report_command_error, report_interaction_error
from .link_blacklist import LinkBlacklistDatabase, LinkBlacklistView
from .storage import RegistrationResult, Storage, utc_now

from .onboarding_members import UnverifiedKickSystem, UnverifiedMemberDatabase, _from_iso, _get_audit_channel
from .loa import LoaDatabase, LoaSystem, register_loa_commands

from .agents import BehaviorAnalyzer, ModeratorAgent, ResponseTemplates, ServerHealthMonitor
from .commands.help import HelpCog
from .data.deletion_protocols import DeletionProtocols, DiscordMessageDeleter, MemberDataRegistry
from .mcp.servers.filesystem_server import FilesystemServer
from .mcp.servers.website_builder_server import DiscordStatsCollector, WebsiteBuilderServer
from .services.event_bus import (
    EVENT_GUILD_JOIN,
    EVENT_GUILD_LEAVE,
    EVENT_ON_MEMBER_JOIN,
    EVENT_ON_MEMBER_REMOVE,
    EVENT_ON_MEMBER_UPDATE,
    EVENT_ON_MESSAGE,
    EVENT_ON_VOICE_STATE_UPDATE,
    EVENT_SECURITY,
    EventBus,
    SecurityEvent,
)


logging.basicConfig(
    level=getattr(logging, SETTINGS.log_level, logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
LOGGER = logging.getLogger("event_scheduler.py")


def _build_cipher() -> tuple[Any | None, Any | None]:
    """Return (encrypt, decrypt) callables for encrypted file storage.

    Uses ``cryptography.Fernet`` when enabled via ENCRYPTION_ENABLED.  A key is
    generated and persisted next to the storage root on first use.  Returns
    (None, None) when encryption is disabled or cryptography is unavailable.
    """
    if not SETTINGS.encryption_enabled:
        return None, None
    try:
        from cryptography.fernet import Fernet
    except ImportError:
        LOGGER.warning(
            "ENCRYPTION_ENABLED=true but 'cryptography' is not installed — "
            "encrypted storage is disabled."
        )
        return None, None
    key_path = SETTINGS.file_storage_dir.parent / ".fernet_key"
    if key_path.exists():
        key = key_path.read_bytes()
    else:
        key = Fernet.generate_key()
        try:
            key_path.parent.mkdir(parents=True, exist_ok=True)
            key_path.write_bytes(key)
        except OSError:
            pass
    fernet = Fernet(key)
    return fernet.encrypt, fernet.decrypt


CREATOR_ACCESS_GRANT_MESSAGES = [
    "You now have access to the bot's Operations Scheduler Creation Command.",
    "Scheduler access enabled. You are ready to create and manage operations events.",
    "Your event creator permissions are live. Use the scheduler command whenever needed.",
    "Access granted. You can now launch operations scheduling flows with the bot.",
]

# Upper bound on reminder advance notice (31 days expressed in minutes).
_MAX_REMINDER_MINUTES: Final[int] = 44_640

_BCT_YES_COOLDOWN: Final[timedelta] = timedelta(minutes=5)  # Cooldown between "yes" replies
_BCT_FLOW_EXPIRY: Final[timedelta] = timedelta(hours=24)  # Auto-expire awaiting flow after 24h
# Example "stronghold" status-feed entries. These are illustrative, not live
# operational data: each row shows a stronghold name plus example status texts
# that could be configured for it (an online state and a rotating state).
_EXAMPLE_STRONGHOLD_ITEMS: Final[tuple[tuple[str, str, str], ...]] = (
    ("🔑 Keymaster", "Keys Distributed", "Keys Rotating"),
    ("🔐 Cypher",    "Ciphers Active",   "Ciphers Rotating"),
    ("🛡️ Auth",      "Tokens Validated", "Regenerating Tokens"),
    ("👁️ IDS",       "Monitoring",       "Connecting New Agent"),
    ("🚪 IAM",       "Monitoring Access", "Idle"),
)
# Example system inventory entries — illustrative only. Each key is a hardware
# component and each value is a sample specification showing what to put there.
_EXAMPLE_SYSTEM_SPECS: Final[dict[str, str]] = {
    "CPU": "Intel Xeon Platinum 8592+ (64C / 128T @ 3.90 GHz)",
    "Memory": "1024 GB DDR5-6400 ECC Registered",
    "Storage": "4 × 7.68 TB NVMe Gen 5 SSD (RAID-10)",
    "Network": "2 × 100 GbE Mellanox ConnectX-7 (Bonded)",
    "GPU": "NVIDIA H100 SXM5 80 GB HBM3",
    "Platform": "Bare-Metal Hyperscale Node — Tier IV DC",
}

# ── Link Blacklist Auto-Actions ───────────────────────────────────────────────
# When a blacklisted link is detected the bot will automatically:
#   1. Delete the message
#   2. Send a 15-second public warning to the user
#   3. Time out the user for BLACKLIST_TIMEOUT_MINUTES

# How long to time out the user (in minutes). Discord maximum: 40 320 (28 days).
BLACKLIST_TIMEOUT_MINUTES: Final[int] = 2
# ─────────────────────────────────────────────────────────────────────────────

# Template names must be lowercase alphanumeric + hyphens, starting with a letter or digit.
_TEMPLATE_NAME_RE: Final = re.compile(r"^[a-z0-9][a-z0-9-]*$")


def _iso_to_unix(iso_str: str) -> int:
    """Convert an ISO-8601 UTC string to a Unix timestamp integer."""
    return int(datetime.fromisoformat(iso_str).timestamp())


def parse_hex_colour(value: str) -> int | None:
    """Parse a hex colour string like `#RRGGBB` or `RRGGBB` into an integer.  Returns None for blank input."""
    stripped = value.strip().lstrip("#")
    if not stripped:
        return None
    if len(stripped) != 6 or not all(c in "0123456789abcdefABCDEF" for c in stripped):
        raise ValueError(
            f"`#{stripped}` is not a valid hex colour. Use format `#RRGGBB`, e.g. `#2ECC71`."
        )
    return int(stripped, 16)


async def _send_audit_log(
    client: discord.Client,
    *,
    title: str,
    description: str,
    color: int = 0xE67E22,
) -> None:
    """Send an audit-log embed to the designated audit channel.  Silently swallows errors."""
    channel_id = SETTINGS.audit_log_channel_id
    if not channel_id:
        return
    ch = client.get_channel(channel_id)
    if not isinstance(ch, discord.TextChannel):
        try:
            ch = await client.fetch_channel(channel_id)
        except (discord.HTTPException, discord.NotFound):
            return
    if not isinstance(ch, discord.TextChannel):
        return
    embed = discord.Embed(title=title, description=description, color=color)
    embed.timestamp = utc_now()
    try:
        await ch.send(embed=embed)
    except discord.HTTPException:
        pass


@dataclass(slots=True)
class EventDraft:
    guild_id: str
    guild_name: str
    creator_id: str
    timezone_name: str
    title: str
    description: str | None
    image_url: str | None
    event_date: datetime
    duration: int
    max_participants: int | None
    ping_role_id: str | None
    allowed_role_id: str | None
    close_at: datetime | None
    template_name: str
    template_display_style: str
    template_accent_colour: int | None
    template_options: list[dict[str, Any]]
    reminders: list[int]
    recurrence: dict[str, Any] | None
    selected_channel_id: int | None = None

    def to_preview_event(self) -> dict[str, Any]:
        return {
            "id": "draft-preview",
            "guild_id": self.guild_id,
            "template_id": "draft-template",
            "channel_id": str(self.selected_channel_id or 0),
            "message_id": None,
            "creator_id": self.creator_id,
            "title": self.title,
            "description": self.description,
            "image_url": self.image_url,
            "event_date": self.event_date,
            "duration": self.duration,
            "max_participants": self.max_participants,
            "ping_role_id": self.ping_role_id,
            "allowed_role_id": self.allowed_role_id,
            "close_at": self.close_at,
            "status": STATUS_OPEN,
            "summary_sent": False,
            "template": {
                "id": "draft-template",
                "guild_id": self.guild_id,
                "name": self.template_name,
                "display_style": self.template_display_style,
                "accent_colour": self.template_accent_colour,
                "is_default": False,
                "is_hidden": True,
                "options": clone_template_options(self.template_options),
            },
            "participants": [],
            "reminders": [
                {
                    "id": f"draft-reminder-{index}",
                    "minutes_before": minutes,
                    "scheduled_at": None,
                    "sent": False,
                }
                for index, minutes in enumerate(self.reminders, start=1)
            ],
            "recurrence": self.recurrence,
        }

    def apply_template(self, template_record: Mapping[str, Any]) -> None:
        self.template_name = str(template_record["name"])
        self.template_display_style = str(template_record.get("display_style", "buttons"))
        self.template_accent_colour = template_record.get("accent_colour")
        self.template_options = clone_template_options(cast(list[dict[str, Any]], template_record.get("options") or []))


def get_template_style(event: Mapping[str, Any]) -> str:
    template = cast(dict[str, Any] | None, event.get("template"))
    if template is None:
        return "buttons"
    return str(template.get("display_style", "buttons"))


def build_event_v2_summary(event: Mapping[str, Any]) -> str:
    event_date = cast(datetime | None, event.get("event_date"))
    close_at = cast(datetime | None, event.get("close_at"))
    lines = [f"# {event['title']}", str(event.get("description") or "No description provided.")]
    if event_date:
        lines.append(f"Starts: {discord.utils.format_dt(event_date, style='F')}")
        lines.append(f"Relative: {discord.utils.format_dt(event_date, style='R')}")
    lines.append(f"Status: {str(event['status']).replace('_', ' ').title()}")
    if event.get("duration"):
        lines.append(f"Duration: {event['duration']} min")
    if close_at:
        lines.append(f"Closes: {discord.utils.format_dt(close_at, style='R')}")
    if event.get("max_participants"):
        active_count = sum(1 for participant in event["participants"] if not participant["is_waitlisted"])
        lines.append(f"Capacity: {active_count}/{event['max_participants']}")
    if event.get("allowed_role_id"):
        lines.append(f"Signup role: <@&{event['allowed_role_id']}>")
    if event.get("image_url"):
        lines.append(f"Image: {event['image_url']}")
    lines.append(f"Event ID: {event['id']}")
    return "\n".join(lines)


def build_event_v2_participants(event: Mapping[str, Any]) -> str:
    template_options = cast(list[dict[str, Any]], event["template"]["options"] if event.get("template") else [])
    sections: list[str] = []
    for option in template_options:
        joined = [
            participant["user_name"]
            for participant in event["participants"]
            if participant["option_emoji"] == option["emoji"] and not participant["is_waitlisted"]
        ]
        waitlisted = [
            f"{participant['user_name']} (WL {participant['waitlist_pos']})"
            for participant in event["participants"]
            if participant["option_emoji"] == option["emoji"] and participant["is_waitlisted"]
        ]
        header = f"## {option['emoji']} {option['label']}"
        if option.get("max_slots") is not None:
            header += f" ({len(joined)}/{option['max_slots']})"
        body_lines = [header]
        body_lines.extend(f"- {name}" for name in joined) if joined else body_lines.append("- No one yet.")
        if waitlisted:
            body_lines.append("Waitlist:")
            body_lines.extend(f"- {name}" for name in waitlisted)
        sections.append("\n".join(body_lines))
    return "\n\n".join(sections) if sections else "## Signups\n- No signup options configured."


def parse_datetime_input(value: str, timezone_name: str) -> datetime:
    value = value.strip()
    formats = ["%Y-%m-%d %H:%M", "%d/%m/%Y %H:%M", "%Y/%m/%d %H:%M"]
    parsed: datetime | None = None
    for time_format in formats:
        try:
            parsed = datetime.strptime(value, time_format)
            break
        except ValueError:
            continue
    if parsed is None:
        raise ValueError("Use YYYY-MM-DD HH:MM or DD/MM/YYYY HH:MM.")
    local_zone = ZoneInfo(timezone_name)
    return parsed.replace(tzinfo=local_zone).astimezone(timezone.utc)


def parse_reminders(value: str | None, default_values: list[int]) -> list[int]:
    if not value:
        return default_values
    result: list[int] = []
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        if not part.isdigit():
            raise ValueError(f"'{part}' is not a valid reminder value. Use positive whole numbers only.")
        minutes = int(part)
        if minutes <= 0:
            raise ValueError("Reminder values must be positive whole numbers.")
        if minutes > _MAX_REMINDER_MINUTES:
            raise ValueError(f"Reminder values cannot exceed {_MAX_REMINDER_MINUTES:,} minutes (~31 days).")
        result.append(minutes)
    return sorted(set(result)) or default_values


def parse_recurrence(value: str | None) -> dict[str, Any] | None:
    if not value:
        return None
    normalized = value.strip().upper()
    if normalized not in {"DAILY", "WEEKLY", "BIWEEKLY", "MONTHLY"}:
        raise ValueError("Recurrence must be DAILY, WEEKLY, BIWEEKLY, or MONTHLY.")
    return {"pattern": normalized, "interval": 1}


def validate_image_url(value: str) -> str | None:
    """Return None for blank input, the URL if it uses https, or raise ValueError."""
    if not value:
        return None
    if not value.startswith("https://"):
        raise ValueError("Image URL must start with https://")
    return value


def get_guild_member(interaction: discord.Interaction) -> discord.Member | None:
    if isinstance(interaction.user, discord.Member):
        return interaction.user
    if interaction.guild is None:
        return None
    return interaction.guild.get_member(interaction.user.id)


def get_signup_display_name(interaction: discord.Interaction) -> str:
    member = get_guild_member(interaction)
    if member is not None:
        return member.display_name
    return interaction.user.display_name


async def require_manage_guild(interaction: discord.Interaction) -> bool:
    member = get_guild_member(interaction)
    if member is None or not member.guild_permissions.manage_guild:
        await interaction.response.send_message("Manage Server permission is required.", ephemeral=True)
        return False
    return True


def is_server_administrator(interaction: discord.Interaction) -> bool:
    """Return True if the interaction user holds the Discord Administrator permission."""
    return isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.administrator


async def require_event_admin(storage: Storage, interaction: discord.Interaction) -> bool:
    user_id = str(interaction.user.id)
    if interaction.guild_id is None:
        await interaction.response.send_message("This command can only be used inside a server.", ephemeral=True)
        return False
    guild_config = await storage.get_guild(str(interaction.guild_id)) or {}
    adm_users: list[str] = guild_config.get("event_administrator_user_ids") or []
    adm_roles: list[str] = guild_config.get("event_administrator_role_ids") or []
    host_users: list[str] = guild_config.get("event_host_user_ids") or []
    host_roles: list[str] = guild_config.get("event_host_role_ids") or []
    all_users = adm_users + host_users
    all_roles = adm_roles + host_roles
    if user_id in all_users:
        return True
    member = get_guild_member(interaction)
    if member is not None:
        member_role_ids = [str(r.id) for r in member.roles]
        if any(r in all_roles for r in member_role_ids):
            return True
    await interaction.response.send_message(
        "Event Administrator or Event Host permission is required.",
        ephemeral=True,
    )
    return False


def short_event_id(event_id: str) -> str:
    return event_id[:8]


def build_bot_presence(message: str) -> tuple[discord.Status, discord.Activity]:
    return (
        discord.Status.online,
        discord.Activity(
            type=discord.ActivityType.watching,
            name=message,
        ),
    )


def _target_db_paths(base_general_path: Path) -> dict[str, Path]:
    root = base_general_path.parent
    return {
        "general": root / "General.db",
        "blacklists": root / "Blacklists.db",
        "onboarding": root / "Onboarding.db",
        "loa": root / "LOA.db",
    }


def prepare_database_paths(base_general_path: Path) -> dict[str, Path]:
    # Files are expected to already be in the new naming layout.
    # This function now only resolves target paths and does not rename/migrate.
    return _target_db_paths(base_general_path)


def is_concluded_event(event: Mapping[str, Any]) -> bool:
    return str(event.get("status")) in {STATUS_COMPLETED, STATUS_CANCELLED}


def is_ongoing_event(event: Mapping[str, Any], now: datetime) -> bool:
    event_date = cast(datetime | None, event.get("event_date"))
    return not is_concluded_event(event) and event_date is not None and event_date <= now


def build_event_directory_entry(event: Mapping[str, Any]) -> str:
    event_date = cast(datetime | None, event.get("event_date"))
    active_count = sum(1 for participant in event["participants"] if not participant["is_waitlisted"])
    when_text = discord.utils.format_dt(event_date, style="R") if event_date else "Unknown time"
    return (
        f"- **{event['title']}**\n"
        f"  ID: `{short_event_id(str(event['id']))}` | Status: {str(event['status']).replace('_', ' ').title()} | {when_text} | {active_count} signed up"
    )


def build_event_directory_section(title: str, events: list[dict[str, Any]], empty_message: str) -> str:
    lines = [f"## {title}"]
    if not events:
        lines.append(f"- {empty_message}")
    else:
        lines.extend(build_event_directory_entry(event) for event in events)
    return "\n".join(lines)


def format_datetime_for_input(value: datetime | None, timezone_name: str) -> str:
    if value is None:
        return ""
    return value.astimezone(ZoneInfo(timezone_name)).strftime("%Y-%m-%d %H:%M")


def normalize_template_option(option: Mapping[str, Any], sort_order: int) -> dict[str, Any]:
    return {
        "emoji": str(option["emoji"]),
        "label": str(option["label"]),
        "max_slots": option.get("max_slots"),
        "sort_order": sort_order,
        "category": str(option.get("category", "signup")),
    }


def clone_template_options(options: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [normalize_template_option(option, index) for index, option in enumerate(options)]


def template_options_equal(left: list[dict[str, Any]], right: list[dict[str, Any]]) -> bool:
    return clone_template_options(left) == clone_template_options(right)


def build_draft_option_overview(draft: EventDraft) -> str:
    lines: list[str] = []
    for index, option in enumerate(draft.template_options):
        slot_suffix = f" ({option['max_slots']} max)" if option.get("max_slots") is not None else ""
        category = str(option["category"]).replace("_", " ").title()
        lines.append(f"{index + 1}. {option['emoji']} {option['label']} [{category}]{slot_suffix}")
    return "\n".join(lines) if lines else "No signup options configured."


def build_draft_status_lines(draft: EventDraft) -> list[str]:
    selected_channel = f"<#{draft.selected_channel_id}>" if draft.selected_channel_id else "No channel selected yet"
    reminders = ", ".join(str(minutes) for minutes in draft.reminders) if draft.reminders else "None"
    recurrence = draft.recurrence["pattern"] if draft.recurrence else "None"
    lines = [
        "Draft preview. Only you can see this until you press Send.",
        f"Selected channel: {selected_channel}",
        f"Template: {draft.template_name}",
        f"Style: {describe_template_style(draft.template_display_style)}",
        f"Signup options: {len(draft.template_options)}",
        f"Reminders: {reminders}",
        f"Recurrence: {recurrence}",
    ]
    if draft.ping_role_id:
        lines.append(f"Ping role: <@&{draft.ping_role_id}>")
    if draft.allowed_role_id:
        lines.append(f"Signup role: <@&{draft.allowed_role_id}>")
    return lines


def build_v2_draft_preview_text(draft: EventDraft, preview_event: Mapping[str, Any]) -> str:
    parts = [
        "# Components v2 Draft Preview",
        "This mirrors the final components event layout before you send it live.",
        "## Draft Settings",
        "\n".join(f"- {line}" for line in build_draft_status_lines(draft)),
        "## Message Body",
        build_event_v2_summary(preview_event),
        "## Signup Board",
        build_event_v2_participants(preview_event),
        "## Draft Option Definitions",
        build_draft_option_overview(draft),
        "The disabled controls below mirror the live event interaction layout.",
    ]
    preview_text = "\n".join(parts)
    return preview_text if len(preview_text) <= 1900 else f"{preview_text[:1897]}..."


def describe_template_style(display_style: str) -> str:
    return {
        "buttons": "Buttons",
        "menu": "Dropdown menu",
        "v2": "Components v2",
    }.get(display_style, display_style.title())


def _filter_templates_for_viewer(
    templates: list[dict[str, Any]],
    viewer_id: str,
) -> list[dict[str, Any]]:
    return [
        t for t in templates
        if t.get("is_default")
        or t.get("is_prefab")
        or not t.get("created_by_id")
        or str(t.get("created_by_id")) == viewer_id
    ]


class DraftActionButton(discord.ui.Button["DraftEventEditorView"]):
    def __init__(self, action: str, label: str, style: discord.ButtonStyle, row: int) -> None:
        super().__init__(label=label, style=style, row=row)
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.handle_action(interaction, self.action)


class DraftTemplateSelect(discord.ui.Select["DraftEventEditorView"]):
    def __init__(self, templates: list[dict[str, Any]], current_name: str, row: int) -> None:
        options = [
            discord.SelectOption(
                label=str(template["name"])[:100],
                value=str(template["name"]),
                description=(
                    f"📌 Prefab · {describe_template_style(str(template.get('display_style', 'v2')))}"
                    if template.get("is_prefab")
                    else f"{describe_template_style(str(template.get('display_style', 'buttons')))} style"
                )[:100],
                default=str(template["name"]) == current_name,
            )
            for template in templates[:25]
        ]
        super().__init__(
            placeholder="Choose a template for this draft",
            min_values=1,
            max_values=1,
            options=options,
            row=row,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        self.view.draft.template_name = self.values[0]
        await self.view.update_message(interaction)



class DraftOptionSelect(discord.ui.Select["DraftEventEditorView"]):
    def __init__(self, editor: "DraftEventEditorView", row: int) -> None:
        options = [
            discord.SelectOption(
                label=f"{index + 1}. {option['label']}"[:100],
                value=str(index),
                emoji=str(option["emoji"]),
                description=f"{str(option['category']).replace('_', ' ').title()} option"[:100],
                default=index == editor.selected_option_index,
            )
            for index, option in enumerate(editor.draft.template_options[:25])
        ]
        super().__init__(
            placeholder="Select a signup option to edit",
            min_values=1,
            max_values=1,
            options=options,
            row=row,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        self.view.selected_option_index = int(self.values[0])
        await self.view.update_message(interaction)


class DraftChannelSelect(discord.ui.ChannelSelect["DraftEventEditorView"]):
    def __init__(self) -> None:
        super().__init__(
            placeholder="Select the channel for the live event post",
            min_values=1,
            max_values=1,
            channel_types=[discord.ChannelType.text],
            row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        channel = self.values[0]
        self.view.draft.selected_channel_id = channel.id
        await self.view.update_message(interaction)


class DraftBasicsModal(discord.ui.Modal):
    def __init__(self, editor: "DraftEventEditorView") -> None:
        super().__init__(title="Edit draft basics")
        self.editor = editor
        self.title_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="Title",
            default=editor.draft.title,
            max_length=MAX_TITLE_LENGTH,
        )
        self.description_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="Description",
            default=editor.draft.description or "",
            required=False,
            style=discord.TextStyle.paragraph,
            max_length=MAX_DESCRIPTION_LENGTH,
        )
        self.add_item(self.title_input)
        self.add_item(self.description_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        self.editor.draft.title = self.title_input.value.strip()
        self.editor.draft.description = self.description_input.value.strip() or None
        await self.editor.refresh_after_modal(interaction)


class DraftScheduleModal(discord.ui.Modal):
    def __init__(self, editor: "DraftEventEditorView") -> None:
        super().__init__(title="Edit draft schedule")
        self.editor = editor
        self.starts_at_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="Start time",
            default=format_datetime_for_input(editor.draft.event_date, editor.draft.timezone_name),
            placeholder="YYYY-MM-DD HH:MM",
        )
        self.duration_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="Duration minutes",
            default=str(editor.draft.duration),
        )
        self.close_at_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="Close time",
            default=format_datetime_for_input(editor.draft.close_at, editor.draft.timezone_name),
            placeholder="Blank to clear",
            required=False,
        )
        self.capacity_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="Max participants",
            default=str(editor.draft.max_participants or ""),
            placeholder="Blank for no cap",
            required=False,
        )
        self.add_item(self.starts_at_input)
        self.add_item(self.duration_input)
        self.add_item(self.close_at_input)
        self.add_item(self.capacity_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            event_date = parse_datetime_input(self.starts_at_input.value, self.editor.draft.timezone_name)
            if event_date <= utc_now():
                raise ValueError("Event start must be in the future.")
            duration = int(self.duration_input.value.strip())
            if duration < 1 or duration > 1440:
                raise ValueError("Duration must be between 1 and 1440 minutes.")
            close_text = self.close_at_input.value.strip()
            close_date = parse_datetime_input(close_text, self.editor.draft.timezone_name) if close_text else None
            if close_date and close_date >= event_date:
                raise ValueError("Close time must be before the event start.")
            capacity_text = self.capacity_input.value.strip()
            max_participants = int(capacity_text) if capacity_text else None
            if max_participants is not None and (max_participants < 1 or max_participants > MAX_PARTICIPANTS_LIMIT):
                raise ValueError(f"Max participants must be between 1 and {MAX_PARTICIPANTS_LIMIT}.")
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        self.editor.draft.event_date = event_date
        self.editor.draft.duration = duration
        self.editor.draft.close_at = close_date
        self.editor.draft.max_participants = max_participants
        await self.editor.refresh_after_modal(interaction)


class DraftOptionsModal(discord.ui.Modal):
    def __init__(self, editor: "DraftEventEditorView") -> None:
        super().__init__(title="Edit draft options")
        self.editor = editor
        self.image_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="Image URL",
            default=editor.draft.image_url or "",
            required=False,
        )
        self.ping_role_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="Ping role ID",
            default=editor.draft.ping_role_id or "",
            required=False,
        )
        self.signup_role_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="Signup role ID",
            default=editor.draft.allowed_role_id or "",
            required=False,
        )
        self.reminders_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="Reminders minutes",
            default=", ".join(str(minutes) for minutes in editor.draft.reminders),
            required=False,
        )
        self.recurrence_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="Recurrence",
            default=editor.draft.recurrence["pattern"] if editor.draft.recurrence else "",
            placeholder="Blank, DAILY, WEEKLY, BIWEEKLY, MONTHLY",
            required=False,
        )
        self.add_item(self.image_input)
        self.add_item(self.ping_role_input)
        self.add_item(self.signup_role_input)
        self.add_item(self.reminders_input)
        self.add_item(self.recurrence_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        try:
            ping_role_id = self._validate_role_id(guild, self.ping_role_input.value.strip())
            signup_role_id = self._validate_role_id(guild, self.signup_role_input.value.strip())
            reminders = parse_reminders(self.reminders_input.value.strip() or None, DEFAULT_REMINDERS)
            recurrence = parse_recurrence(self.recurrence_input.value.strip() or None)
            image_url = validate_image_url(self.image_input.value.strip())
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        self.editor.draft.image_url = image_url
        self.editor.draft.ping_role_id = ping_role_id
        self.editor.draft.allowed_role_id = signup_role_id
        self.editor.draft.reminders = reminders
        self.editor.draft.recurrence = recurrence
        await self.editor.refresh_after_modal(interaction)

    @staticmethod
    def _validate_role_id(guild: discord.Guild | None, value: str) -> str | None:
        if not value:
            return None
        if not value.isdigit():
            raise ValueError("Role IDs must be numeric.")
        if guild is not None and guild.get_role(int(value)) is None:
            raise ValueError(f"Role `{value}` was not found in this server.")
        return value


class DraftSignupOptionModal(discord.ui.Modal):
    def __init__(self, editor: "DraftEventEditorView", option_index: int | None = None) -> None:
        super().__init__(title="Add signup option" if option_index is None else "Edit signup option")
        self.editor = editor
        self.option_index = option_index
        option = editor.draft.template_options[option_index] if option_index is not None else None
        self.emoji_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="Emoji",
            default=str(option["emoji"]) if option else "",
            max_length=20,
        )
        self.label_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="Label",
            default=str(option["label"]) if option else "",
            max_length=80,
        )
        self.category_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="Category",
            default=str(option["category"]) if option else "signup",
            placeholder="signup, maybe, or decline",
            max_length=20,
        )
        self.max_slots_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="Max slots",
            default="" if option is None or option.get("max_slots") is None else str(option["max_slots"]),
            placeholder="Blank for unlimited",
            required=False,
            max_length=6,
        )
        self.add_item(self.emoji_input)
        self.add_item(self.label_input)
        self.add_item(self.category_input)
        self.add_item(self.max_slots_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        emoji = self.emoji_input.value.strip()
        label = self.label_input.value.strip()
        category = self.category_input.value.strip().lower()
        max_slots_text = self.max_slots_input.value.strip()
        if not emoji:
            await interaction.response.send_message("Emoji is required.", ephemeral=True)
            return
        if not label:
            await interaction.response.send_message("Label is required.", ephemeral=True)
            return
        if category not in {"signup", "maybe", "decline"}:
            await interaction.response.send_message("Category must be signup, maybe, or decline.", ephemeral=True)
            return
        max_slots = None
        if max_slots_text:
            if not max_slots_text.isdigit() or int(max_slots_text) < 1:
                await interaction.response.send_message("Max slots must be a positive whole number or left blank.", ephemeral=True)
                return
            max_slots = int(max_slots_text)
            if max_slots > MAX_PARTICIPANTS_LIMIT:
                await interaction.response.send_message(
                    f"Max slots cannot exceed {MAX_PARTICIPANTS_LIMIT}.", ephemeral=True
                )
                return

        updated_option = normalize_template_option({
            "emoji": emoji,
            "label": label,
            "max_slots": max_slots,
            "category": category,
        }, self.option_index if self.option_index is not None else len(self.editor.draft.template_options))
        if self.option_index is None:
            self.editor.draft.template_options.append(updated_option)
            self.editor.selected_option_index = len(self.editor.draft.template_options) - 1
        else:
            self.editor.draft.template_options[self.option_index] = updated_option
            self.editor.selected_option_index = self.option_index
        self.editor.reindex_draft_options()
        await self.editor.refresh_after_modal(interaction)


class SaveTemplateModal(discord.ui.Modal):
    def __init__(self, editor: "DraftEventEditorView", overwrite: bool = False) -> None:
        super().__init__(title="Save as Template")
        self.editor = editor
        self.name_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="Template name",
            placeholder="e.g. my-custom-op",
            max_length=50,
        )
        current_colour = editor.draft.template_accent_colour
        self.colour_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="Accent colour (hex, e.g. #2ECC71)",
            default=f"#{current_colour:06X}" if current_colour is not None else "",
            placeholder="#RRGGBB  —  leave blank for default",
            max_length=7,
            required=False,
        )
        self.add_item(self.name_input)
        self.add_item(self.colour_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.guild_id is None:
            await interaction.response.send_message("This can only be used inside a server.", ephemeral=True)
            return
        user_id = str(interaction.user.id)
        guild_config = await self.editor.bot.storage.get_guild(str(interaction.guild_id))
        host_users: list[str] = (guild_config or {}).get("event_host_user_ids") or []
        host_roles: list[str] = (guild_config or {}).get("event_host_role_ids") or []
        member = interaction.user if isinstance(interaction.user, discord.Member) else interaction.guild.get_member(interaction.user.id)
        has_host_user = user_id in host_users
        has_host_role = member is not None and any(str(r.id) in host_roles for r in member.roles)
        if not (has_host_user or has_host_role):
            await interaction.response.send_message(
                "Only Event Hosts can save new templates.",
                ephemeral=True,
            )
            return
        raw_name = self.name_input.value.strip().lower().replace(" ", "-")
        if not raw_name:
            await interaction.response.send_message("Template name is required.", ephemeral=True)
            return
        if not _TEMPLATE_NAME_RE.match(raw_name):
            await interaction.response.send_message(
                "Template name may only contain lowercase letters, digits, and hyphens, "
                "and must start with a letter or digit.",
                ephemeral=True,
            )
            return
        try:
            accent_colour = parse_hex_colour(self.colour_input.value)
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        creator_name = interaction.user.display_name
        try:
            await self.editor.bot.storage.save_user_template(
                str(interaction.guild_id),
                name=raw_name,
                display_style=self.editor.draft.template_display_style,
                accent_colour=accent_colour,
                options=self.editor.draft.template_options,
                created_by_id=user_id,
                created_by_name=creator_name,
            )
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        self.editor.templates = await self.editor.bot.storage.list_templates(str(interaction.guild_id))
        await interaction.response.defer()
        if self.editor.message is not None:
            await self.editor.message.edit(**self.editor.build_message_kwargs())
        await interaction.followup.send(
            f"Template `{raw_name}` saved by **{creator_name}**. It now appears in the template list.",
            ephemeral=True,
        )


class OverwriteTemplateModal(discord.ui.Modal):
    """Modal for overwriting an existing user-created template with the current draft options."""

    def __init__(self, editor: "DraftEventEditorView") -> None:
        super().__init__(title="Overwrite Existing Template")
        self.editor = editor
        self.name_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="Template name to overwrite",
            placeholder="e.g. my-custom-op",
            max_length=50,
            default=editor.draft.template_name,
        )
        current_colour = editor.draft.template_accent_colour
        self.colour_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="Accent colour (hex, e.g. #2ECC71)",
            default=f"#{current_colour:06X}" if current_colour is not None else "",
            placeholder="#RRGGBB  —  leave blank for default",
            max_length=7,
            required=False,
        )
        self.add_item(self.name_input)
        self.add_item(self.colour_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.guild_id is None:
            await interaction.response.send_message("This can only be used inside a server.", ephemeral=True)
            return
        user_id = str(interaction.user.id)
        guild_config = await self.editor.bot.storage.get_guild(str(interaction.guild_id))
        host_users: list[str] = (guild_config or {}).get("event_host_user_ids") or []
        host_roles: list[str] = (guild_config or {}).get("event_host_role_ids") or []
        member = interaction.user if isinstance(interaction.user, discord.Member) else interaction.guild.get_member(interaction.user.id)
        has_host_user = user_id in host_users
        has_host_role = member is not None and any(str(r.id) in host_roles for r in member.roles)
        if not (has_host_user or has_host_role):
            await interaction.response.send_message(
                "Only Event Hosts can overwrite templates.",
                ephemeral=True,
            )
            return
        raw_name = self.name_input.value.strip().lower().replace(" ", "-")
        if not raw_name:
            await interaction.response.send_message("Template name is required.", ephemeral=True)
            return
        if not _TEMPLATE_NAME_RE.match(raw_name):
            await interaction.response.send_message(
                "Template name may only contain lowercase letters, digits, and hyphens, "
                "and must start with a letter or digit.",
                ephemeral=True,
            )
            return
        existing = await self.editor.bot.storage.get_template(str(interaction.guild_id), name=raw_name)
        if existing is None:
            await interaction.response.send_message(
                f"Template `{raw_name}` was not found. Use **Save as New Template** instead.",
                ephemeral=True,
            )
            return
        if existing.get("is_default") or not existing.get("created_by_id"):
            await interaction.response.send_message(
                f"Template `{raw_name}` is a built-in default template and cannot be overwritten.",
                ephemeral=True,
            )
            return
        if str(existing.get("created_by_id")) != user_id:
            await interaction.response.send_message(
                f"You can only overwrite templates you created. Template `{raw_name}` was created by someone else.",
                ephemeral=True,
            )
            return
        creator_name = interaction.user.display_name
        try:
            accent_colour = parse_hex_colour(self.colour_input.value)
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        try:
            await self.editor.bot.storage.overwrite_user_template(
                str(interaction.guild_id),
                name=raw_name,
                display_style=self.editor.draft.template_display_style,
                accent_colour=accent_colour,
                options=self.editor.draft.template_options,
                updated_by_id=user_id,
                updated_by_name=creator_name,
            )
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        self.editor.templates = await self.editor.bot.storage.list_templates(str(interaction.guild_id))
        await interaction.response.defer()
        if self.editor.message is not None:
            await self.editor.message.edit(**self.editor.build_message_kwargs())
        await interaction.followup.send(
            f"Template `{raw_name}` overwritten by **{creator_name}**.",
            ephemeral=True,
        )




def _make_done_layout_view(text: str) -> discord.ui.LayoutView:
    """Return a minimal LayoutView containing a single TextDisplay.

    Used when a draft message was sent as a Components v2 message
    (IS_COMPONENTS_V2 flag is permanent once set, so we cannot switch back
    to plain text content — the done state must also use a LayoutView).
    """
    view: discord.ui.LayoutView = discord.ui.LayoutView(timeout=None)
    container = cast(discord.ui.Container[Any], discord.ui.Container(accent_colour=0x99AAB5))
    container.add_item(discord.ui.TextDisplay(text))
    view.add_item(container)
    return view

class DraftV2ActionButton(discord.ui.Button["DraftV2EditorLayoutView"]):
    def __init__(self, action: str, label: str, style: discord.ButtonStyle) -> None:
        super().__init__(label=label, style=style)
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.editor.handle_action(interaction, self.action)


class DraftV2TemplateSelect(discord.ui.Select["DraftV2EditorLayoutView"]):
    def __init__(self, templates: list[dict[str, Any]], current_name: str) -> None:
        options = [
            discord.SelectOption(
                label=str(template["name"])[:100],
                value=str(template["name"]),
                description=f"{describe_template_style(str(template.get('display_style', 'buttons')))} style"[:100],
                default=str(template["name"]) == current_name,
            )
            for template in templates[:25]
        ]
        super().__init__(
            placeholder="Choose a template for this draft",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        editor = self.view.editor
        selected = editor.get_template_by_name(self.values[0])
        if selected is not None:
            editor.draft.apply_template(selected)
            editor.selected_option_index = 0
        await editor.update_message(interaction)


class DraftV2OptionSelect(discord.ui.Select["DraftV2EditorLayoutView"]):
    def __init__(self, editor: "DraftEventEditorView") -> None:
        options = [
            discord.SelectOption(
                label=f"{index + 1}. {option['label']}"[:100],
                value=str(index),
                emoji=str(option["emoji"]),
                description=f"{str(option['category']).replace('_', ' ').title()} option"[:100],
                default=index == editor.selected_option_index,
            )
            for index, option in enumerate(editor.draft.template_options[:25])
        ]
        super().__init__(
            placeholder="Select a signup option to edit",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        self.view.editor.selected_option_index = int(self.values[0])
        await self.view.editor.update_message(interaction)


class DraftV2ChannelSelect(discord.ui.ChannelSelect["DraftV2EditorLayoutView"]):
    def __init__(self) -> None:
        super().__init__(
            placeholder="Select the channel for the live event post",
            min_values=1,
            max_values=1,
            channel_types=[discord.ChannelType.text],
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        self.view.editor.draft.selected_channel_id = self.values[0].id
        await self.view.editor.update_message(interaction)


class DraftV2EditorLayoutView(discord.ui.LayoutView):
    """Components v2 layout view for the event draft editor.

    Renders a live-preview container mirroring the final event card and a
    separate editor-controls container with all draft management actions.
    """

    def __init__(self, editor: "DraftEventEditorView") -> None:
        super().__init__(timeout=1800)
        self.editor = editor
        self._rebuild()

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await report_interaction_error(interaction, error, logger=LOGGER, scope="draft-v2-editor", item=item)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if str(interaction.user.id) != self.editor.draft.creator_id:
            await interaction.response.send_message(
                "Only the draft creator can edit or send this event.", ephemeral=True
            )
            return False
        return True

    def _rebuild(self) -> None:
        self.clear_items()
        draft = self.editor.draft
        preview_event = draft.to_preview_event()
        template_options = cast(list[dict[str, Any]], preview_event.get("template", {}).get("options") or [])

        # --- Container 1: live-event preview ---
        accent = draft.template_accent_colour if draft.template_accent_colour is not None else EMBED_COLORS.get(str(preview_event.get("status", STATUS_OPEN)), 0x2ECC71)
        preview = cast(discord.ui.Container[Any], discord.ui.Container(accent_colour=accent))
        preview.add_item(discord.ui.TextDisplay(build_event_v2_summary(preview_event)))
        preview.add_item(discord.ui.Separator())
        preview.add_item(discord.ui.TextDisplay(build_event_v2_participants(preview_event)))

        if template_options:
            signup_row = cast(discord.ui.ActionRow[Any], discord.ui.ActionRow())
            preview_select: discord.ui.Select[Any] = discord.ui.Select(
                placeholder="Choose your signup option",
                options=[
                    discord.SelectOption(
                        label=str(opt["label"])[:100],
                        value=str(opt["emoji"]),
                        emoji=str(opt["emoji"]),
                    )
                    for opt in template_options
                ],
                disabled=True,
            )
            signup_row.add_item(preview_select)
            preview.add_item(signup_row)

        withdraw_row = cast(discord.ui.ActionRow[Any], discord.ui.ActionRow())
        withdraw_row.add_item(
            discord.ui.Button(label="Withdraw", style=discord.ButtonStyle.secondary, disabled=True)
        )
        preview.add_item(withdraw_row)
        self.add_item(preview)

        # --- Container 2: draft editor controls ---
        status_lines = build_draft_status_lines(draft)
        editor_panel = cast(discord.ui.Container[Any], discord.ui.Container(accent_colour=0x5865F2))
        editor_panel.add_item(
            discord.ui.TextDisplay("**Draft Settings**\n" + "\n".join(f"- {line}" for line in status_lines))
        )
        editor_panel.add_item(discord.ui.Separator())

        if self.editor.mode == "send":
            ch_row = cast(discord.ui.ActionRow[Any], discord.ui.ActionRow())
            ch_row.add_item(DraftV2ChannelSelect())
            editor_panel.add_item(ch_row)

            btn_row = cast(discord.ui.ActionRow[Any], discord.ui.ActionRow())
            btn_row.add_item(DraftV2ActionButton("send", "Send", discord.ButtonStyle.success))
            btn_row.add_item(DraftV2ActionButton("back", "Back", discord.ButtonStyle.secondary))
            btn_row.add_item(DraftV2ActionButton("cancel", "Discard", discord.ButtonStyle.danger))
            editor_panel.add_item(btn_row)

        elif self.editor.mode == "option_manage":
            if draft.template_options:
                opt_row = cast(discord.ui.ActionRow[Any], discord.ui.ActionRow())
                opt_row.add_item(DraftV2OptionSelect(self.editor))
                editor_panel.add_item(opt_row)

            btn_row = cast(discord.ui.ActionRow[Any], discord.ui.ActionRow())
            btn_row.add_item(DraftV2ActionButton("edit_signup_option", "Edit Current", discord.ButtonStyle.secondary))
            btn_row.add_item(DraftV2ActionButton("add_signup_option", "Add Option", discord.ButtonStyle.secondary))
            btn_row.add_item(DraftV2ActionButton("remove_signup_option", "Remove Option", discord.ButtonStyle.secondary))
            btn_row.add_item(DraftV2ActionButton("save_template", "Save as Template", discord.ButtonStyle.primary))
            btn_row.add_item(DraftV2ActionButton("back", "Back", discord.ButtonStyle.secondary))
            editor_panel.add_item(btn_row)

        elif self.editor.mode == "template_options":
            btn_row = cast(discord.ui.ActionRow[Any], discord.ui.ActionRow())
            btn_row.add_item(DraftV2ActionButton("save_template_new", "Save as New Template", discord.ButtonStyle.primary))
            btn_row.add_item(DraftV2ActionButton("overwrite_template", "Overwrite Existing", discord.ButtonStyle.secondary))
            btn_row.add_item(DraftV2ActionButton("back", "Back", discord.ButtonStyle.secondary))
            editor_panel.add_item(btn_row)

        else:  # "edit" mode (default)
            tpl_row = cast(discord.ui.ActionRow[Any], discord.ui.ActionRow())
            tpl_row.add_item(DraftV2TemplateSelect(self.editor.templates, draft.template_name))
            editor_panel.add_item(tpl_row)

            btn_row = cast(discord.ui.ActionRow[Any], discord.ui.ActionRow())
            btn_row.add_item(DraftV2ActionButton("basics", "Edit Basics", discord.ButtonStyle.primary))
            btn_row.add_item(DraftV2ActionButton("schedule", "Edit Schedule", discord.ButtonStyle.primary))
            btn_row.add_item(DraftV2ActionButton("options", "Edit Settings", discord.ButtonStyle.primary))
            btn_row.add_item(DraftV2ActionButton("manage_signup_options", "Edit Signup Options", discord.ButtonStyle.secondary))
            btn_row.add_item(DraftV2ActionButton("template_options", "Template Options", discord.ButtonStyle.secondary))
            btn_row2 = cast(discord.ui.ActionRow[Any], discord.ui.ActionRow())
            btn_row2.add_item(DraftV2ActionButton("finish", "Finish Editing", discord.ButtonStyle.success))
            editor_panel.add_item(btn_row)
            editor_panel.add_item(btn_row2)

        self.add_item(editor_panel)

        # Ensure callbacks on nested items resolve back to this LayoutView.
        for _nested in self.walk_children():
            setattr(_nested, "_view", self)


class DraftEventEditorView(discord.ui.View):
    def __init__(self, bot: "SchedulerBot", draft: EventDraft, templates: list[dict[str, Any]]) -> None:
        super().__init__(timeout=1800)
        self.bot = bot
        self.draft = draft
        self.templates = templates
        self.mode = "edit"
        self.selected_option_index = 0
        self.message: discord.InteractionMessage | None = None
        self.configure_items()

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await report_interaction_error(interaction, error, logger=LOGGER, scope="draft-event-editor", item=item)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if str(interaction.user.id) != self.draft.creator_id:
            await interaction.response.send_message("Only the draft creator can edit or send this event.", ephemeral=True)
            return False
        return True

    def current_template(self) -> dict[str, Any]:
        for template in self.templates:
            if str(template["name"]).lower() == self.draft.template_name.lower():
                return template
        return self.templates[0]

    def get_template_by_name(self, name: str) -> dict[str, Any] | None:
        for template in self.templates:
            if str(template["name"]).lower() == name.lower():
                return template
        return None

    def reindex_draft_options(self) -> None:
        self.draft.template_options = clone_template_options(self.draft.template_options)
        if not self.draft.template_options:
            self.selected_option_index = 0
            return
        self.selected_option_index = max(0, min(self.selected_option_index, len(self.draft.template_options) - 1))

    def build_message_kwargs(self) -> dict[str, Any]:
        preview_event = self.draft.to_preview_event()
        status_text = "\n".join(build_draft_status_lines(self.draft))
        if get_template_style(preview_event) == "v2":
            return {
                "content": None,
                "embed": None,
                "view": DraftV2EditorLayoutView(self),
            }

        preview_embed = build_event_embed(preview_event)
        preview_embed.set_footer(text="Draft preview • Not live yet")
        return {
            "content": status_text,
            "embed": preview_embed,
            "view": self,
        }

    def configure_items(self) -> None:
        self.clear_items()
        if self.mode == "send":
            self.add_item(DraftChannelSelect())
            self.add_item(DraftActionButton("send", "Send", discord.ButtonStyle.success, row=1))
            self.add_item(DraftActionButton("back", "Back", discord.ButtonStyle.secondary, row=1))
            self.add_item(DraftActionButton("cancel", "Discard", discord.ButtonStyle.danger, row=1))
            return

        template_options = self.draft.template_options
        style = self.draft.template_display_style
        preview_rows = 0

        if style == "buttons":
            for index, option in enumerate(template_options):
                style_value = discord.ButtonStyle.success
                if option["category"] == "decline":
                    style_value = discord.ButtonStyle.danger
                elif option["category"] == "maybe":
                    style_value = discord.ButtonStyle.secondary
                row = index // 5
                preview_rows = max(preview_rows, row + 1)
                self.add_item(
                    discord.ui.Button(
                        label=str(option["label"])[:80],
                        emoji=str(option["emoji"]),
                        style=style_value,
                        disabled=True,
                        row=row,
                    )
                )
        else:
            select_options = [
                discord.SelectOption(
                    label=str(option["label"])[:100],
                    value=str(option["emoji"]),
                    emoji=str(option["emoji"]),
                    description=f"{str(option['category']).title()} option"[:100],
                )
                for option in template_options
            ]
            if select_options:
                self.add_item(
                    discord.ui.Select(
                        placeholder="Draft signup preview",
                        options=select_options,
                        disabled=True,
                        row=0,
                    )
                )
                preview_rows = 1

        withdraw_row = min(preview_rows, 2)
        self.add_item(
            discord.ui.Button(
                label="Withdraw",
                style=discord.ButtonStyle.secondary,
                disabled=True,
                row=withdraw_row,
            )
        )
        preview_rows = max(preview_rows, withdraw_row + 1)
        if self.mode == "option_manage":
            if self.draft.template_options:
                self.add_item(DraftOptionSelect(self, row=3))
            self.add_item(DraftActionButton("edit_signup_option", "Edit Current", discord.ButtonStyle.secondary, row=4))
            self.add_item(DraftActionButton("add_signup_option", "Add Option", discord.ButtonStyle.secondary, row=4))
            self.add_item(DraftActionButton("remove_signup_option", "Remove Option", discord.ButtonStyle.secondary, row=4))
            self.add_item(DraftActionButton("save_template", "Save as Template", discord.ButtonStyle.primary, row=4))
            self.add_item(DraftActionButton("back", "Back", discord.ButtonStyle.secondary, row=4))
            return

        if self.mode == "template_options":
            self.add_item(DraftActionButton("save_template_new", "Save as New Template", discord.ButtonStyle.primary, row=3))
            self.add_item(DraftActionButton("overwrite_template", "Overwrite Existing", discord.ButtonStyle.secondary, row=3))
            self.add_item(DraftActionButton("back", "Back", discord.ButtonStyle.secondary, row=3))
            return

        template_row = min(preview_rows, 3)
        self.add_item(DraftTemplateSelect(self.templates, self.draft.template_name, row=template_row))
        edit_buttons_row = template_row + 1
        if edit_buttons_row < 4:
            self.add_item(DraftActionButton("basics", "Edit Basics", discord.ButtonStyle.primary, row=edit_buttons_row))
            self.add_item(DraftActionButton("schedule", "Edit Schedule", discord.ButtonStyle.primary, row=edit_buttons_row))
            self.add_item(DraftActionButton("options", "Edit Settings", discord.ButtonStyle.primary, row=edit_buttons_row))
            self.add_item(DraftActionButton("manage_signup_options", "Edit Signup Options", discord.ButtonStyle.secondary, row=edit_buttons_row))
            self.add_item(DraftActionButton("template_options", "Template Options", discord.ButtonStyle.secondary, row=edit_buttons_row))
            self.add_item(DraftActionButton("finish", "Finish Editing", discord.ButtonStyle.success, row=4))
        else:
            # Only row 4 available (unusual: buttons-style template with 6+ options)
            self.add_item(DraftActionButton("basics", "Edit Basics", discord.ButtonStyle.primary, row=4))
            self.add_item(DraftActionButton("schedule", "Edit Schedule", discord.ButtonStyle.primary, row=4))
            self.add_item(DraftActionButton("options", "Edit Settings", discord.ButtonStyle.primary, row=4))
            self.add_item(DraftActionButton("manage_signup_options", "Edit Signup Options", discord.ButtonStyle.secondary, row=4))
            self.add_item(DraftActionButton("finish", "Finish Editing", discord.ButtonStyle.success, row=4))

    async def update_message(self, interaction: discord.Interaction) -> None:
        self.configure_items()
        await interaction.response.edit_message(**self.build_message_kwargs())

    async def refresh_after_modal(self, interaction: discord.Interaction) -> None:
        self.configure_items()
        await interaction.response.defer()
        if self.message is not None:
            await self.message.edit(**self.build_message_kwargs())

    async def handle_action(self, interaction: discord.Interaction, action: str) -> None:
        if action == "basics":
            await interaction.response.send_modal(DraftBasicsModal(self))
            return
        if action == "schedule":
            await interaction.response.send_modal(DraftScheduleModal(self))
            return
        if action == "options":
            await interaction.response.send_modal(DraftOptionsModal(self))
            return
        if action == "manage_signup_options":
            self.mode = "option_manage"
            await self.update_message(interaction)
            return
        if action == "edit_signup_option":
            if not self.draft.template_options:
                await interaction.response.send_message("There are no signup options to edit.", ephemeral=True)
                return
            await interaction.response.send_modal(DraftSignupOptionModal(self, self.selected_option_index))
            return
        if action == "add_signup_option":
            if len(self.draft.template_options) >= MAX_TEMPLATE_OPTIONS:
                await interaction.response.send_message(f"A template can have at most {MAX_TEMPLATE_OPTIONS} signup options.", ephemeral=True)
                return
            await interaction.response.send_modal(DraftSignupOptionModal(self))
            return
        if action == "remove_signup_option":
            if len(self.draft.template_options) <= 1:
                await interaction.response.send_message("At least one signup option must remain.", ephemeral=True)
                return
            self.draft.template_options.pop(self.selected_option_index)
            self.reindex_draft_options()
            await self.update_message(interaction)
            return
        if action == "save_template":
            await interaction.response.send_modal(SaveTemplateModal(self, overwrite=False))
            return
        if action == "finish":
            self.mode = "send"
            await self.update_message(interaction)
            return
        if action == "template_options":
            self.mode = "template_options"
            await self.update_message(interaction)
            return
        if action == "save_template_new":
            await interaction.response.send_modal(SaveTemplateModal(self, overwrite=False))
            return
        if action == "overwrite_template":
            await interaction.response.send_modal(OverwriteTemplateModal(self))
            return
        if action == "back":
            self.mode = "edit"
            await self.update_message(interaction)
            return
        if action == "cancel":
            if self.draft.template_display_style == "v2":
                await interaction.response.edit_message(view=_make_done_layout_view("Draft discarded."))
            else:
                await interaction.response.edit_message(content="Draft discarded.", embed=None, view=None)
            self.stop()
            return
        if action == "send":
            await self.send_live_event(interaction)
            return

    async def send_live_event(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.guild_id is None:
            await interaction.response.send_message("This command can only be used inside a server.", ephemeral=True)
            return
        if self.draft.selected_channel_id is None:
            await interaction.response.send_message("Select a target channel before sending the event.", ephemeral=True)
            return

        guild_config = await self.bot.storage.ensure_guild(str(interaction.guild_id), interaction.guild.name)
        allowed_channels = guild_config["allowed_channel_ids"]
        if allowed_channels and str(self.draft.selected_channel_id) not in allowed_channels:
            await interaction.response.send_message("That channel is not in the allowed event channel list.", ephemeral=True)
            return

        channel = interaction.guild.get_channel(self.draft.selected_channel_id)
        if not isinstance(channel, discord.TextChannel):
            await interaction.response.send_message("Select a text channel for the live event post.", ephemeral=True)
            return

        bot_user = self.bot.user
        if bot_user is None:
            await interaction.response.send_message("Bot user state is unavailable right now. Try again in a moment.", ephemeral=True)
            return
        bot_member = interaction.guild.get_member(bot_user.id)
        if bot_member is None:
            try:
                bot_member = await interaction.guild.fetch_member(bot_user.id)
            except (discord.HTTPException, discord.Forbidden):
                await interaction.response.send_message("I could not resolve my guild permissions for that channel.", ephemeral=True)
                return
        resolved = channel.permissions_for(bot_member)
        if not (resolved.administrator or resolved.send_messages):
            await interaction.response.send_message("I cannot send messages to that channel.", ephemeral=True)
            return

        template_record = await self.bot.storage.get_template(str(interaction.guild_id), name=self.draft.template_name)
        if template_record is None:
            await interaction.response.send_message("The selected template no longer exists.", ephemeral=True)
            return

        template_id = str(template_record["id"])
        base_options = cast(list[dict[str, Any]], template_record.get("options") or [])
        if not template_options_equal(self.draft.template_options, base_options):
            hidden_template = await self.bot.storage.create_hidden_template_variant(
                str(interaction.guild_id),
                base_name=self.draft.template_name,
                display_style=self.draft.template_display_style,
                options=self.draft.template_options,
            )
            template_id = str(hidden_template["id"])

        await interaction.response.defer()
        event = await self.bot.storage.create_event(
            guild_id=str(interaction.guild_id),
            channel_id=str(channel.id),
            creator_id=self.draft.creator_id,
            title=self.draft.title,
            description=self.draft.description,
            image_url=self.draft.image_url,
            event_date=self.draft.event_date,
            duration=self.draft.duration,
            max_participants=self.draft.max_participants,
            ping_role_id=self.draft.ping_role_id,
            allowed_role_id=self.draft.allowed_role_id,
            close_at=self.draft.close_at,
            template_id=template_id,
            reminders=self.draft.reminders,
            recurrence=self.draft.recurrence,
        )
        message = await self.bot.publish_event(event, channel)
        event["message_id"] = str(message.id)
        if self.message is not None:
            done_text = f"Event sent to {channel.mention}. Event ID: `{event['id']}` (short: `{short_event_id(event['id'])}`)."
            if self.draft.template_display_style == "v2":
                await self.message.edit(view=_make_done_layout_view(done_text))
            else:
                await self.message.edit(content=done_text, embed=None, view=None)
        self.stop()



class SignupButton(discord.ui.Button["EventSignupView"]):
    def __init__(self, event_id: str, emoji: str, label: str, disabled: bool) -> None:
        super().__init__(
            style=discord.ButtonStyle.primary,
            label=label,
            emoji=emoji,
            custom_id=f"{EVENT_BUTTON_PREFIX}:{event_id}:{emoji}",
            disabled=disabled,
        )
        self.event_id = event_id
        self.option_emoji = emoji

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.handle_signup(interaction, self.event_id, self.option_emoji)


class SignupSelect(discord.ui.Select["EventSignupView"]):
    def __init__(self, event_id: str, template_options: list[dict[str, Any]], disabled: bool) -> None:
        select_options = [
            discord.SelectOption(
                label=option["label"][:100],
                emoji=option["emoji"],
                value=option["emoji"],
                description=self._build_description(option),
            )
            for option in template_options
        ]
        super().__init__(
            placeholder="Choose your signup option",
            min_values=1,
            max_values=1,
            options=select_options,
            custom_id=f"{EVENT_SELECT_PREFIX}:{event_id}",
            disabled=disabled,
        )
        self.event_id = event_id

    @staticmethod
    def _build_description(option: dict[str, Any]) -> str | None:
        max_slots = option.get("max_slots")
        category = str(option.get("category", "signup")).title()
        if max_slots is None:
            return category[:100]
        return f"{category} • {max_slots} slot(s)"[:100]

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.handle_signup(interaction, self.event_id, self.values[0])


class WithdrawButton(discord.ui.Button["EventSignupView"]):
    def __init__(self, event_id: str, disabled: bool) -> None:
        super().__init__(
            style=discord.ButtonStyle.secondary,
            label="Withdraw",
            custom_id=f"{EVENT_WITHDRAW_PREFIX}:{event_id}",
            disabled=disabled,
        )
        self.event_id = event_id

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.handle_withdraw(interaction, self.event_id)


class EventSignupLayoutView(discord.ui.LayoutView):
    def __init__(self, bot: "SchedulerBot", event: dict[str, Any]) -> None:
        super().__init__(timeout=None)
        disabled = event["status"] != STATUS_OPEN
        template_options = cast(list[dict[str, Any]], event["template"]["options"] if event["template"] else [])
        template_colour = event["template"].get("accent_colour") if event.get("template") else None
        event_accent = template_colour if template_colour is not None else EMBED_COLORS.get(event["status"], 0x2ECC71)
        container = cast(discord.ui.Container[Any], discord.ui.Container(accent_colour=event_accent))
        container.add_item(discord.ui.TextDisplay(build_event_v2_summary(event)))
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(build_event_v2_participants(event)))

        signup_row = cast(discord.ui.ActionRow[Any], discord.ui.ActionRow())
        signup_row.add_item(SignupSelect(event["id"], template_options, disabled))
        container.add_item(signup_row)

        withdraw_row = cast(discord.ui.ActionRow[Any], discord.ui.ActionRow())
        withdraw_row.add_item(WithdrawButton(event["id"], disabled))
        container.add_item(withdraw_row)

        self.add_item(container)
        # Ensure nested ActionRow children keep a reference to this LayoutView.
        for _nested in self.walk_children():
            setattr(_nested, "_view", self)
        self.bot = bot

    async def handle_signup(self, interaction: discord.Interaction, event_id: str, emoji: str) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("This can only be used inside a server.", ephemeral=True)
            return
        event = await self.bot.storage.get_event(event_id)
        if event is None:
            await interaction.response.send_message("Event not found.", ephemeral=True)
            return
        if event["allowed_role_id"]:
            member = interaction.user if isinstance(interaction.user, discord.Member) else interaction.guild.get_member(interaction.user.id)
            if member is None or not any(str(role.id) == event["allowed_role_id"] for role in member.roles):
                await interaction.response.send_message("You do not have the required role for this event.", ephemeral=True)
                return
        try:
            result = await self.bot.storage.register_participant(event_id, str(interaction.user.id), get_signup_display_name(interaction), emoji)
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        updated_event = await self.bot.storage.get_event(event_id)
        if updated_event is not None:
            await self.bot.refresh_event_message(updated_event)
        message = self._registration_message(updated_event, result)
        await interaction.response.send_message(message, ephemeral=True)
        if result.promoted_user_id:
            await self.bot.notify_promoted_user(result.promoted_user_id, updated_event)

    async def handle_withdraw(self, interaction: discord.Interaction, event_id: str) -> None:
        try:
            result = await self.bot.storage.withdraw_participant(event_id, str(interaction.user.id))
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        updated_event = await self.bot.storage.get_event(event_id)
        if updated_event is not None:
            await self.bot.refresh_event_message(updated_event)
        await interaction.response.send_message("You have been removed from the event.", ephemeral=True)
        if result.promoted_user_id:
            await self.bot.notify_promoted_user(result.promoted_user_id, updated_event)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await report_interaction_error(
            interaction,
            error,
            logger=LOGGER,
            scope="event-signup-layout-view",
            item=item,
        )

    def _registration_message(self, event: dict[str, Any] | None, result: RegistrationResult) -> str:
        if event is None:
            return "Your registration was updated."
        if result.action == "joined":
            return f"You are registered for {event['title']}."
        if result.action == "waitlisted":
            return f"That slot is full. You were added to the waitlist at position {result.waitlist_pos}."
        if result.action == "changed":
            return f"Your signup choice for {event['title']} was updated."
        return "Your registration was updated."


class EventDirectoryLayoutView(discord.ui.LayoutView):
    def __init__(
        self,
        ongoing_events: list[dict[str, Any]],
        planned_events: list[dict[str, Any]],
        concluded_events: list[dict[str, Any]],
    ) -> None:
        super().__init__(timeout=180)
        container = cast(discord.ui.Container[Any], discord.ui.Container(accent_colour=0x3498DB))
        container.add_item(
            discord.ui.TextDisplay(
                "# Event Directory\nUse the shown short event ID with `/event delete`, or pick the event from autocomplete."
            )
        )
        container.add_item(discord.ui.Separator())
        container.add_item(
            discord.ui.TextDisplay(
                build_event_directory_section(
                    "Ongoing Events",
                    ongoing_events,
                    "No events are currently active or in progress.",
                )
            )
        )
        container.add_item(discord.ui.Separator())
        container.add_item(
            discord.ui.TextDisplay(
                build_event_directory_section(
                    "Planned & Upcoming",
                    planned_events,
                    "No upcoming events are scheduled.",
                )
            )
        )
        container.add_item(discord.ui.Separator())
        container.add_item(
            discord.ui.TextDisplay(
                build_event_directory_section(
                    "Concluded Events",
                    concluded_events,
                    f"No concluded events are stored yet. The bot keeps the most recent {MAX_CONCLUDED_EVENTS} concluded events.",
                )
            )
        )
        self.add_item(container)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await report_interaction_error(interaction, error, logger=LOGGER, scope="event-directory", item=item)


class CreatorAccessGrantedLayoutView(discord.ui.LayoutView):
    def __init__(self, user_id: str, variant_message: str) -> None:
        super().__init__(timeout=None)
        container = cast(discord.ui.Container[Any], discord.ui.Container(accent_colour=0x57F287))
        container.add_item(
            discord.ui.TextDisplay(
                "\n".join(
                    [
                        "# Operations Scheduler Access Granted",
                        f"<@{user_id}>",
                        variant_message,
                        "",
                        "You can now use `/event create` to start building events.",
                    ]
                )
            )
        )
        container.add_item(discord.ui.Separator())

        status_row = cast(discord.ui.ActionRow[Any], discord.ui.ActionRow())
        status_row.add_item(
            discord.ui.Button(
                label="Access Active: /event create",
                style=discord.ButtonStyle.success,
                disabled=True,
            )
        )
        container.add_item(status_row)
        self.add_item(container)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await report_interaction_error(interaction, error, logger=LOGGER, scope="creator-access-granted", item=item)


class EventSignupView(discord.ui.View):
    def __init__(self, bot: "SchedulerBot", event: dict[str, Any]) -> None:
        super().__init__(timeout=None)
        disabled = event["status"] != STATUS_OPEN
        template_options = cast(list[dict[str, Any]], event["template"]["options"] if event["template"] else [])
        template_style = get_template_style(event)
        if template_style == "menu":
            self.add_item(SignupSelect(event["id"], template_options, disabled))
        else:
            for option in template_options:
                self.add_item(SignupButton(event["id"], option["emoji"], option["label"], disabled))
        self.add_item(WithdrawButton(event["id"], disabled))
        self.bot = bot

    async def handle_signup(self, interaction: discord.Interaction, event_id: str, emoji: str) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("This can only be used inside a server.", ephemeral=True)
            return
        event = await self.bot.storage.get_event(event_id)
        if event is None:
            await interaction.response.send_message("Event not found.", ephemeral=True)
            return
        if event["allowed_role_id"]:
            member = interaction.user if isinstance(interaction.user, discord.Member) else interaction.guild.get_member(interaction.user.id)
            if member is None or not any(str(role.id) == event["allowed_role_id"] for role in member.roles):
                await interaction.response.send_message("You do not have the required role for this event.", ephemeral=True)
                return
        try:
            result = await self.bot.storage.register_participant(event_id, str(interaction.user.id), get_signup_display_name(interaction), emoji)
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        updated_event = await self.bot.storage.get_event(event_id)
        if updated_event is not None:
            await self.bot.refresh_event_message(updated_event)
        message = self._registration_message(updated_event, result)
        await interaction.response.send_message(message, ephemeral=True)
        if result.promoted_user_id:
            await self.bot.notify_promoted_user(result.promoted_user_id, updated_event)

    async def handle_withdraw(self, interaction: discord.Interaction, event_id: str) -> None:
        try:
            result = await self.bot.storage.withdraw_participant(event_id, str(interaction.user.id))
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        updated_event = await self.bot.storage.get_event(event_id)
        if updated_event is not None:
            await self.bot.refresh_event_message(updated_event)
        await interaction.response.send_message("You have been removed from the event.", ephemeral=True)
        if result.promoted_user_id:
            await self.bot.notify_promoted_user(result.promoted_user_id, updated_event)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await report_interaction_error(
            interaction,
            error,
            logger=LOGGER,
            scope="event-signup-view",
            item=item,
        )

    def _registration_message(self, event: dict[str, Any] | None, result: RegistrationResult) -> str:
        if event is None:
            return "Your registration was updated."
        if result.action == "joined":
            return f"You are registered for {event['title']}."
        if result.action == "waitlisted":
            return f"That slot is full. You were added to the waitlist at position {result.waitlist_pos}."
        if result.action == "changed":
            return f"Your signup choice for {event['title']} was updated."
        return "Your registration was updated."


# ─────────────────────────────────────────────────────────────────────────────


class SchedulerBot(commands.Bot):
    def __init__(
        self,
        storage: Storage,
        blacklist_db: BlacklistDatabase,
        db_paths: dict[str, Path],
    ) -> None:
        intents = discord.Intents.default()
        intents.guilds = True
        intents.members = True
        intents.message_content = True
        status, activity = build_bot_presence(SETTINGS.bot_status_messages[0])
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=intents,
            status=status,
            activity=activity,
        )
        self._db_paths = db_paths
        self.storage = storage
        self.blacklist_db = blacklist_db
        self.link_blacklist_db = LinkBlacklistDatabase(str(db_paths["blacklists"]))
        _uv_db = UnverifiedMemberDatabase(str(db_paths["onboarding"]))
        self.unverified_system = UnverifiedKickSystem(self, _uv_db)
        _loa_db = LoaDatabase(str(db_paths["loa"]))
        self.loa_system = LoaSystem(self, _loa_db)
        # ── AI / Security subsystems ──────────────────────────────────────
        self.event_bus = EventBus()
        encrypt, decrypt = _build_cipher()
        self.filesystem = FilesystemServer(
            SETTINGS.file_storage_dir,
            encrypt=encrypt,
            decrypt=decrypt,
        )
        self.website_builder = WebsiteBuilderServer(str(SETTINGS.website_output_dir))
        self.behavior_analyzer = BehaviorAnalyzer()
        self.moderator = ModeratorAgent()
        self.response_templates = ResponseTemplates()
        self.health_monitor = ServerHealthMonitor()
        self.deletion_protocols = DeletionProtocols(
            registry=MemberDataRegistry(),
            message_deleter=DiscordMessageDeleter(timedelta(days=SETTINGS.data_retention_days)),
            file_cleaner=self.filesystem.delete_guild_files,
        )
        self.event_bus.subscribe(EVENT_SECURITY, self._handle_security_event)
        self._api_server = None
        self._latency_alerted_at: datetime | None = None
        self._last_presence_message: str | None = None
        self._boot_started_at: datetime = utc_now()
        self._online_notice_sent: bool = False
        # BCT deadline extension flow tracking
        self._awaiting_bct_date: dict[int, int] = {}  # user_id -> reminder_message_id
        self._awaiting_bct_yes: dict[int, tuple[int, datetime]] = {}  # reminder_message_id -> (user_id, timestamp)
        self._bct_yes_cooldowns: dict[int, datetime] = {}  # user_id -> last "yes" reply time
        self._status_notice_message: discord.Message | None = None
        self._uptime_history_path: Path = Path(self._db_paths["general"]).parent / "uptime_history.json"
        self._restart_count: int = 0
        self._last_shutdown_at: datetime | None = None
        self.tree.on_error = self._handle_tree_error

    async def _handle_tree_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        command_obj = getattr(interaction, "command", None)
        command_name = getattr(command_obj, "qualified_name", None) or "unknown"
        await report_interaction_error(
            interaction,
            error,
            logger=LOGGER,
            scope=f"app-command:{command_name}",
        )

    @staticmethod
    def _format_elapsed(seconds: float) -> str:
        rounded = max(0, int(round(seconds)))
        minutes, secs = divmod(rounded, 60)
        if minutes:
            return f"{minutes}m {secs}s"
        return f"{secs}s"

    @staticmethod
    def _check_db_health(path: str) -> str:
        """Return a status string for a single SQLite database file."""
        if not os.path.exists(path):
            return "❌ Not Found"
        try:
            conn = sqlite3.connect(path, timeout=2)
            conn.execute("SELECT 1")
            conn.close()
            return "✅ Connected & Synced"
        except Exception:
            return "⚠️ Present — Not Responding"

    async def _resolve_channel_health(self, channel_id: int) -> str:
        if not channel_id:
            return "not configured"
        channel_obj = self.get_channel(channel_id)
        if not isinstance(channel_obj, discord.TextChannel):
            try:
                channel_obj = await self.fetch_channel(channel_id)
            except (discord.HTTPException, discord.NotFound):
                return f"missing ({channel_id})"
        if not isinstance(channel_obj, discord.TextChannel):
            return f"not-text ({channel_id})"
        return f"ok #{channel_obj.name} ({channel_obj.id})"

    async def _log_startup_health_check(self) -> None:
        command_names = {cmd.name for cmd in self.tree.get_commands()}
        expected_commands = {"event", "onboarding", "loa"}
        missing_commands = sorted(expected_commands - command_names)

        channel_checks = await asyncio.gather(
            self._resolve_channel_health(SETTINGS.audit_log_channel_id),
            self._resolve_channel_health(SETTINGS.bot_status_channel_id),
        )

        db_checks = {
            alias: self._check_db_health(str(path))
            for alias, path in self._db_paths.items()
        }

        LOGGER.info(
            "Startup health check | commands=%d missing=%s | channels: audit=%s status=%s | db=%s",
            len(command_names),
            ", ".join(missing_commands) if missing_commands else "none",
            channel_checks[0],
            channel_checks[1],
            "; ".join(f"{alias}:{status}" for alias, status in db_checks.items()),
        )

    async def _send_online_status_notice(self) -> None:
        channel_id = SETTINGS.bot_status_channel_id or SETTINGS.audit_log_channel_id
        if not channel_id:
            return

        ch = self.get_channel(channel_id)
        if not isinstance(ch, discord.TextChannel):
            try:
                ch = await self.fetch_channel(channel_id)
            except (discord.HTTPException, discord.NotFound):
                return
        if not isinstance(ch, discord.TextChannel):
            return

        view = self._build_status_notice_content()
        try:
            sent = cast(discord.Message, await ch.send(view=view))
            self._status_notice_message = sent
            if not self.update_status_notice_loop.is_running():
                self.update_status_notice_loop.start()
        except discord.HTTPException as exc:
            LOGGER.warning("Failed to send online status notice: %s", exc)

    def _load_uptime_history(self) -> None:
        if not self._uptime_history_path.exists():
            return
        try:
            data = json.loads(self._uptime_history_path.read_text(encoding="utf-8"))
            self._restart_count = int(data.get("restart_count", 0))
            raw_shutdown = data.get("last_shutdown_at")
            if raw_shutdown:
                self._last_shutdown_at = datetime.fromisoformat(raw_shutdown)
        except Exception:
            pass

    def _save_uptime_history(self) -> None:
        try:
            data = {
                "restart_count": self._restart_count + 1,
                "last_shutdown_at": utc_now().isoformat(),
            }
            self._uptime_history_path.write_text(
                json.dumps(data, indent=2), encoding="utf-8"
            )
        except Exception:
            pass

    def _build_status_notice_content(self, *, last_updated_at: datetime | None = None) -> discord.ui.LayoutView:
        now = utc_now()
        total_elapsed = (now - self._boot_started_at).total_seconds()
        started_ts = discord.utils.format_dt(self._boot_started_at, style="F")
        online_ts = discord.utils.format_dt(now, style="F")

        container = cast(
            discord.ui.Container[Any],
            discord.ui.Container(accent_colour=0x2ECC71),
        )
        container.add_item(discord.ui.TextDisplay("## ✅ Event Scheduler Back Online"))
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(
            "The bot is connected and operational after startup/restart."
        ))
        container.add_item(discord.ui.TextDisplay(
            f"**Performance Metrics**\n"
            f"- Total startup time: {self._format_elapsed(total_elapsed)}\n"
            f"- Connected guilds: {len(self.guilds)}"
        ))

        _db_aliases: list[tuple[str, str]] = [
            ("🍂 General", str(self._db_paths["general"])),
            ("🔒 Warden", str(self._db_paths["blacklists"])),
            ("🏰 Citadel", str(self._db_paths["onboarding"])),
            ("📍 Meridian", str(self._db_paths["loa"])),
        ]
        _db_lines = "\n".join(
            f"- {alias} — {self._check_db_health(path)}"
            for alias, path in _db_aliases
        )
        stronghold_lines = self._build_example_stronghold_lines()
        stronghold_display = "\n".join(f"- {line}" for line in stronghold_lines)
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(
            f"**Data Stores**\n{_db_lines}"
        ))
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(
            "**Example: Stronghold Status Feed**\n"
            "-# Example entries only — shows the layout and the status text each "
            "stronghold slot can hold. Live stronghold feeds are configured per deployment.\n"
            f"{stronghold_display}"
        ))

        timeline_text = (
            "**Timeline**\n"
            f"- Started: {started_ts}\n"
            f"- Online: {online_ts}\n"
            f"- Duration: {self._format_elapsed(total_elapsed)}"
        )
        if last_updated_at is not None:
            updated_ts = discord.utils.format_dt(last_updated_at, style="R")
            timeline_text += f"\n- Last updated: {updated_ts}"
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(timeline_text))

        uptime_lines = f"- Total restarts: {self._restart_count}"
        if self._last_shutdown_at is not None:
            shutdown_ts = discord.utils.format_dt(self._last_shutdown_at, style="F")
            shutdown_rel = discord.utils.format_dt(self._last_shutdown_at, style="R")
            uptime_lines += f"\n- Last shutdown: {shutdown_ts} ({shutdown_rel})"
        else:
            uptime_lines += "\n- Last shutdown: No record found"
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(f"**Uptime & History**\n{uptime_lines}"))

        spec_lines = "\n".join(f"- **{k}:** example: {v}" for k, v in _EXAMPLE_SYSTEM_SPECS.items())
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(
            "**Example: System Specs**\n"
            "-# Example inventory entries — replace with the deployment's actual "
            "hardware specifications for every component listed.\n"
            f"{spec_lines}"
        ))

        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(
            "-# Discord can take a short time to reflect online status across all guilds after reconnect."
        ))

        view = discord.ui.LayoutView()
        view.add_item(container)
        return view

    def _choose_random_presence_message(self) -> str:
        messages = SETTINGS.bot_status_messages
        if len(messages) == 1:
            selected = messages[0]
        else:
            candidates = [message for message in messages if message != self._last_presence_message]
            selected = random.choice(candidates or messages)
        self._last_presence_message = selected
        return selected

    def _build_example_stronghold_lines(self) -> list[str]:
        return [
            f"{name} — example statuses: {online} / {offline}"
            for name, online, offline in _EXAMPLE_STRONGHOLD_ITEMS
        ]

    async def _update_random_presence(self) -> None:
        selected_message = self._choose_random_presence_message()
        status, activity = build_bot_presence(selected_message)
        await self.change_presence(status=status, activity=activity)

    async def setup_hook(self) -> None:
        await self.storage.setup()
        await self.blacklist_db.setup()
        await self.link_blacklist_db.setup()
        await self.unverified_system._db.setup()
        await self.loa_system._db.setup()
        await self._register_commands()
        await self.add_cog(HelpCog(self))
        if SETTINGS.unit_guild_ids or SETTINGS.workshop_guild_ids:
            for gid in SETTINGS.unit_guild_ids + SETTINGS.workshop_guild_ids:
                guild_obj = discord.Object(id=gid)
                await self.tree.sync(guild=guild_obj)
        await self.tree.sync()
        await self._load_persistent_views()
        self.scheduler_loop.start()
        self.unverified_kick_loop.start()
        self.loa_check_loop.start()
        self.rotate_presence_loop.change_interval(minutes=SETTINGS.bot_status_rotation_minutes)
        self.rotate_presence_loop.start()
        self.gateway_health_loop.start()
        self._start_api_server()

    async def close(self) -> None:
        if self.scheduler_loop.is_running():
            self.scheduler_loop.cancel()
        if self.unverified_kick_loop.is_running():
            self.unverified_kick_loop.cancel()
        if self.loa_check_loop.is_running():
            self.loa_check_loop.cancel()
        if self.rotate_presence_loop.is_running():
            self.rotate_presence_loop.cancel()
        if self.update_status_notice_loop.is_running():
            self.update_status_notice_loop.cancel()
        if self.gateway_health_loop.is_running():
            self.gateway_health_loop.cancel()

        self._stop_api_server()
        self._save_uptime_history()
        await self.storage.close()
        await self.blacklist_db.close()
        await self.link_blacklist_db.close()
        await self.unverified_system._db.close()
        await self.loa_system._db.close()
        await super().close()

    def _start_api_server(self) -> None:
        if not SETTINGS.api_enabled:
            return
        if not SETTINGS.api_token:
            LOGGER.warning("BOT_API_ENABLED=true but BOT_API_TOKEN is empty; API server not started.")
            return
        if self._api_server is not None and self._api_server.is_running:
            return
        try:
            from pybot.api.server import ApiContext, ApiServer, create_app

            context = ApiContext(
                bot_name="Event Scheduler V2",
                guild_count=lambda: len(self.guilds),
                latency_ms=lambda: (self.latency or 0.0) * 1000.0,
                gateway_ready=lambda: self.is_ready(),
                security_events=lambda: self.event_bus.recent_security_events(limit=12),
                database_health=lambda: "ready",
                database_connections=lambda: 1 if getattr(self.storage, "_connection", None) is not None else 0,
                agent_uptime_s=lambda: (utc_now() - self._boot_started_at).total_seconds(),
            )
            app = create_app(context, cors_origins=SETTINGS.api_cors_origins)
            self._api_server = ApiServer(app, host=SETTINGS.api_host, port=SETTINGS.api_port)
            self._api_server.start()
            LOGGER.info("REST API running at http://%s:%s", SETTINGS.api_host, SETTINGS.api_port)
        except Exception as exc:
            LOGGER.exception("Failed to start REST API server: %s", exc)

    def _stop_api_server(self) -> None:
        if self._api_server is None:
            return
        try:
            self._api_server.shutdown()
        except Exception as exc:
            LOGGER.warning("Error stopping REST API server: %s", exc)
        finally:
            self._api_server = None

    async def on_ready(self) -> None:
        self.event_bus.gateway_ready()
        if self.user:
            await self._update_random_presence()
            _, activity = build_bot_presence(self._last_presence_message or SETTINGS.bot_status_messages[0])
            LOGGER.info("Logged in as %s (%s)", self.user, self.user.id)
            LOGGER.info("Presence set to %s: %s", activity.type.name, activity.name)

        if not self._online_notice_sent:
            pruned_count = await self.unverified_system.remove_stale_timers(
                trigger="Startup verification timer audit",
            )
            if pruned_count:
                LOGGER.info("Startup verification timer audit removed %d stale timer(s).", pruned_count)
            await self._log_startup_health_check()
            self._load_uptime_history()
            await self._send_online_status_notice()
            self._online_notice_sent = True

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or message.guild is None or not message.content:
            return

        # Handle BCT deadline extension flow
        await self._handle_bct_reply_flow(message)
        
        # Extend verification timer for Training Company members who send messages
        if message.guild is not None:
            member = message.guild.get_member(message.author.id)
            if member is not None:
                await self._extend_training_company_timer(member)
        
        try:
            matched = await self.link_blacklist_db.check_message(
                str(message.guild.id), message.content
            )
        except Exception as exc:
            LOGGER.error("Link blacklist check failed: %s", exc)
            matched = None
        if matched:
            # 1. Delete the message.
            try:
                await message.delete()
            except discord.HTTPException:
                pass

            # 2. Warn the user.
            try:
                _warning_container = cast(
                    discord.ui.Container[Any],
                    discord.ui.Container(accent_colour=0xE67E22),
                )
                _warning_container.add_item(discord.ui.TextDisplay("## ⛔ Blacklisted Link Removed"))
                _warning_container.add_item(discord.ui.Separator())
                _warning_container.add_item(discord.ui.TextDisplay(
                    f"{message.author.mention}, your message was removed because it contained a blacklisted link.\n"
                    f"You have been timed out for **{BLACKLIST_TIMEOUT_MINUTES} minute(s)**.\n"
                    "If you believe this is a mistake, contact staff."
                ))
                _warning_view = discord.ui.LayoutView()
                _warning_view.add_item(_warning_container)
                await message.channel.send(
                    view=_warning_view,
                    allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
                    delete_after=15,
                )
            except discord.HTTPException:
                pass

            # 3. Time out the user.
            member = message.guild.get_member(message.author.id)
            if member is not None:
                try:
                    await member.timeout(
                        timedelta(minutes=BLACKLIST_TIMEOUT_MINUTES),
                        reason="Sent a blacklisted link",
                    )
                except discord.HTTPException as exc:
                    LOGGER.warning("Could not timeout %s: %s", member, exc)

            # 4. Audit log — v2 component message.
            _audit_ch_id = SETTINGS.audit_log_channel_id
            if _audit_ch_id:
                _audit_ch = self.get_channel(_audit_ch_id)
                if not isinstance(_audit_ch, discord.TextChannel):
                    try:
                        _audit_ch = await self.fetch_channel(_audit_ch_id)
                    except (discord.HTTPException, discord.NotFound):
                        _audit_ch = None
                if isinstance(_audit_ch, discord.TextChannel):
                    _ts = discord.utils.format_dt(utc_now(), style="F")
                    _container = cast(
                        discord.ui.Container[Any],
                        discord.ui.Container(accent_colour=0xE74C3C),
                    )
                    _container.add_item(discord.ui.TextDisplay(
                        f"## 🚫 Blacklisted Link Detected"
                    ))
                    _container.add_item(discord.ui.Separator())
                    _container.add_item(discord.ui.TextDisplay(
                        f"**User:** {message.author.mention} (`{message.author.id}`)\n"
                        f"**Server:** {message.guild.name}\n"
                        f"**Channel:** <#{message.channel.id}>\n"
                        f"**Action taken:** timed out for {BLACKLIST_TIMEOUT_MINUTES}m\n"
                        f"**Matched pattern:** `{matched}`"
                    ))
                    _container.add_item(discord.ui.Separator())
                    _container.add_item(discord.ui.TextDisplay(
                        f"**Message preview:**\n{message.content[:300]}"
                    ))
                    _container.add_item(discord.ui.Separator())
                    _container.add_item(discord.ui.TextDisplay(f"-# {_ts}"))
                    _view = discord.ui.LayoutView()
                    _view.add_item(_container)
                    try:
                        await _audit_ch.send(view=_view)
                    except discord.HTTPException:
                        pass
            return

        if SETTINGS.moderation_enabled:
            await self._run_message_moderation(message)

        context = await self.get_context(message)
        if context.valid:
            await self.invoke(context)
            return

    async def _run_message_moderation(self, message: discord.Message) -> None:
        """Feed the AI moderation agent and apply safe decisions (delete/warn/timeout)."""
        if message.author.bot or message.guild is None:
            return
        self.behavior_analyzer.record_message(str(message.author.id))
        decision = self.moderator.analyze_message(message.content)
        if not decision.is_actionable:
            behavior_decision = self.moderator.handle_behavior(
                self.behavior_analyzer.profile(str(message.author.id))
            )
            if behavior_decision.is_actionable:
                decision = behavior_decision
        if not decision.is_actionable:
            return

        await self.event_bus.record_security(SecurityEvent(
            kind=f"moderation.{decision.action}",
            guild_id=str(message.guild.id),
            actor_id=None,
            target_id=str(message.author.id),
            severity=decision.severity if decision.severity in {"warning", "critical"} else "warning",
            summary=decision.reason,
            metadata={
                "rule": decision.action,
                "matched": decision.matched,
                "confidence": round(decision.confidence, 2),
            },
        ))

        if not SETTINGS.auto_moderation_actions:
            return

        member = message.guild.get_member(message.author.id)
        if member is None:
            return
        try:
            if decision.action == "delete":
                await message.delete()
            elif decision.action == "warn":
                warning = self.response_templates.render_safe(
                    "warning",
                    str(message.guild.id),
                    {"mention": message.author.mention},
                )
                await message.channel.send(
                    warning,
                    delete_after=10,
                    allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
                )
            elif decision.action == "timeout":
                await member.timeout(
                    timedelta(minutes=10),
                    reason=decision.reason,
                )
        except discord.HTTPException as exc:
            LOGGER.warning("Auto-moderation action failed: %s", exc)

    async def on_member_join(self, member: discord.Member) -> None:
        await self.unverified_system.on_member_join(member)
        self.behavior_analyzer.record_join(str(member.id))
        await self.event_bus.publish(EVENT_ON_MEMBER_JOIN, member)

        if self.response_templates.has_guild_template(str(member.guild.id), "welcome"):
            channel = member.guild.system_channel
            if channel is not None:
                welcome = self.response_templates.render_safe(
                    "welcome",
                    str(member.guild.id),
                    {
                        "mention": member.mention,
                        "name": member.name,
                        "server": member.guild.name,
                    },
                )
                try:
                    await channel.send(
                        welcome,
                        allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
                    )
                except discord.HTTPException:
                    pass

        entry = await self.blacklist_db.get_entry(
            guild_id=str(member.guild.id),
            target_id=str(member.id),
            target_type="user",
        )
        if entry is None:
            return
        reason_text = f"\n**Reason:** {entry.reason}" if entry.reason else ""
        await _send_audit_log(
            self,
            title="⚠️ Blacklisted User Joined",
            description=(
                f"**User:** {member.mention} (`{member.id}`)\n"
                f"**Username:** {member.name}\n"
                f"**Guild:** {member.guild.name} (`{member.guild.id}`)\n"
                f"**Blacklisted by:** {entry.added_by_name} on <t:{_iso_to_unix(entry.added_at)}:D>{reason_text}"
            ),
            color=0xE74C3C,
        )

    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        await self.unverified_system.on_member_update(before, after)
        if before.roles != after.roles:
            self.behavior_analyzer.record_role_change(str(after.id))
            await self.event_bus.publish(EVENT_ON_MEMBER_UPDATE, before, after)

    async def on_member_remove(self, member: discord.Member) -> None:
        await self.unverified_system.on_member_remove(member)
        await self.event_bus.publish(EVENT_ON_MEMBER_REMOVE, member)
        if SETTINGS.moderation_enabled:
            report = await self.deletion_protocols.on_member_leave(member.guild, str(member.id))
            LOGGER.info(
                "Member leave data cleanup for %s in guild %s: %s",
                member.id,
                member.guild.id,
                report.to_dict(),
            )

    async def on_guild_join(self, guild: discord.Guild) -> None:
        await self.event_bus.publish(EVENT_GUILD_JOIN, guild)

    async def on_guild_remove(self, guild: discord.Guild) -> None:
        await self.event_bus.publish(EVENT_GUILD_LEAVE, str(guild.id))
        report = await self.deletion_protocols.on_guild_remove(str(guild.id))
        LOGGER.info(
            "Guild leave data cleanup for %s: %s",
            guild.id,
            report.to_dict(),
        )

    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        self.behavior_analyzer.record_reaction(str(payload.user_id), received=False)

    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        await self.event_bus.publish(EVENT_ON_VOICE_STATE_UPDATE, member, before, after)

    async def _handle_security_event(self, event: SecurityEvent) -> None:
        color = (
            0xE74C3C
            if event.severity == "critical"
            else (0xE67E22 if event.severity == "warning" else 0x5865F2)
        )
        await _send_audit_log(
            self,
            title=f"🛡️ Security Event",
            description=(
                f"**Kind:** {event.kind}\n"
                f"**Guild:** `{event.guild_id}`\n"
                f"**Target:** `{event.target_id or 'n/a'}`\n"
                f"**Summary:** {event.summary}"
            ),
            color=color,
        )

    async def _extend_training_company_timer(self, member: discord.Member) -> None:
        """Extend verification timer for Training Company members when they send a message.
        
        This prevents auto-kicking verified users when drill sergeants aren't actively
        training them. Each message extends the timer by 24 hours.
        """
        from .config import SETTINGS
        
        training_company_role_id = SETTINGS.training_company_role_id
        if not training_company_role_id:
            return
        
        if training_company_role_id not in [r.id for r in member.roles]:
            return
        
        # Only extend if they have a pending verification record
        record = await self.unverified_system._db.get_pending(str(member.guild.id), str(member.id))
        if not record:
            return
        
        # Extend by 24 hours (1 day)
        EXTENSION_HOURS = 24
        
        await self.unverified_system.extend_timer(
            member=member,
            additional_hours=EXTENSION_HOURS,
            trigger="Message activity (Training Company member)",
        )

    async def _handle_bct_reply_flow(self, message: discord.Message) -> None:
        """Handle replies to 5-hour reminder for BCT deadline extension flow."""
        if message.guild is None or message.author.bot:
            return
        
        # Check if this is a reply to a reminder message expecting "yes"
        if message.reference and message.reference.message_id:
            reminder_msg_id = message.reference.message_id
            
            # Check if user is responding "yes" to a reminder
            if reminder_msg_id in self._awaiting_bct_yes:
                entry = self._awaiting_bct_yes[reminder_msg_id]
                expected_user_id = entry[0] if isinstance(entry, tuple) else entry
                if message.author.id != expected_user_id:
                    return
                
                content = message.content.strip().lower()
                if content in ("yes", "y"):
                    # Rate limit: check cooldown for "yes" replies
                    now = utc_now()
                    last_yes = self._bct_yes_cooldowns.get(message.author.id)
                    if last_yes and now - last_yes < _BCT_YES_COOLDOWN:
                        try:
                            await message.reply(
                                f"Please wait before replying again. You can respond in "
                                f"{int((_BCT_YES_COOLDOWN - (now - last_yes)).total_seconds() / 60)} minute(s).",
                                mention_author=False,
                                delete_after=10
                            )
                        except discord.HTTPException:
                            pass
                        return
                    
                    # Update cooldown
                    self._bct_yes_cooldowns[message.author.id] = now
                    
                    # Remove from awaiting yes
                    del self._awaiting_bct_yes[reminder_msg_id]
                    
                    # Mark user as awaiting date input
                    self._awaiting_bct_date[message.author.id] = reminder_msg_id
                    
                    # Ask for the training date
                    try:
                        await message.reply(
                            "Thank you. Please provide the date of your scheduled BCT.\n"
                            "You can use either:\n"
                            "• **Month/Day/Year** format (e.g., `01/15/2026`) — treated as UTC\n"
                            "• **Discord timestamp** (e.g., `<t:1736985600:F>` or `<t:1736985600:D>`) — auto-converts to your timezone",
                            mention_author=False
                        )
                    except discord.HTTPException:
                        pass
                    return
            
            # Check if user is providing a date
            if message.author.id in self._awaiting_bct_date:
                reminder_msg_id = self._awaiting_bct_date[message.author.id]
                
                # Parse date: try Discord timestamp first, then Month/Day/Year
                import re
                content = message.content.strip()
                training_date = None
                
                # Try Discord timestamp format: <t:UNIX_TIMESTAMP:FORMAT>
                timestamp_pattern = r'<t:(\d+):[tTdDfFrR]?>'
                ts_match = re.match(timestamp_pattern, content)
                if ts_match:
                    try:
                        unix_ts = int(ts_match.group(1))
                        training_date = datetime.fromtimestamp(unix_ts, tz=timezone.utc)
                    except (ValueError, OSError):
                        pass
                
                # Fallback to Month/Day/Year format (treated as UTC)
                if training_date is None:
                    date_pattern = r'^(\d{1,2})/(\d{1,2})/(\d{4})$'
                    match = re.match(date_pattern, content)
                    if not match:
                        try:
                            await message.reply(
                                "Invalid date format. Please use **Month/Day/Year** format (e.g., `01/15/2026`) "
                                "or a **Discord timestamp** (e.g., `<t:1736985600:F>`).",
                                mention_author=False
                            )
                        except discord.HTTPException:
                            pass
                        return
                    
                    month, day, year = map(int, match.groups())
                    try:
                        training_date = datetime(year, month, day, tzinfo=timezone.utc)
                    except ValueError:
                        try:
                            await message.reply(
                                "Invalid date. Please provide a valid date.",
                                mention_author=False
                            )
                        except discord.HTTPException:
                            pass
                        return
                
                # Check if date is in the future
                now = utc_now()
                if training_date <= now:
                    try:
                        await message.reply(
                            "The training date must be in the future. Please provide a valid future date.",
                            mention_author=False
                        )
                    except discord.HTTPException:
                        pass
                    return
                
                # Get the pending record
                record = await self.unverified_system._db.get_pending_with_reminder(
                    str(message.guild.id), str(message.author.id)
                )
                if not record:
                    try:
                        await message.reply(
                            "No active verification timer found. Please contact staff.",
                            mention_author=False
                        )
                    except discord.HTTPException:
                        pass
                    del self._awaiting_bct_date[message.author.id]
                    return
                
                # Check if BCT extension already applied
                if record.get("bct_extension_applied"):
                    try:
                        await message.reply(
                            "A BCT extension has already been applied to your timer. "
                            "Please contact a Drill Sergeant or S1 personnel for further assistance.",
                            mention_author=False
                        )
                    except discord.HTTPException:
                        pass
                    del self._awaiting_bct_date[message.author.id]
                    return
                
                # Calculate new deadline: 48 hours after training date
                new_deadline = training_date + timedelta(hours=48)
                current_expires = _from_iso(record["expires_at"])
                
                # Only extend if new deadline is later than current
                if new_deadline <= current_expires:
                    # Calculate remaining time until current deadline
                    now = utc_now()
                    remaining_seconds = (current_expires - now).total_seconds()
                    if remaining_seconds > 0:
                        remaining_hours = int(remaining_seconds / 3600)
                        remaining_minutes = int((remaining_seconds % 3600) / 60)
                        if remaining_hours > 0:
                            remaining_str = f"{remaining_hours}h {remaining_minutes}m"
                        else:
                            remaining_str = f"{remaining_minutes}m"
                    else:
                        remaining_str = "expired"
                    
                    try:
                        await message.reply(
                            f"The calculated deadline (48 hours after your training on "
                            f"{discord.utils.format_dt(training_date, style='F')}) is not later than "
                            f"your current deadline ({discord.utils.format_dt(current_expires, style='F')}).\n\n"
                            f"**Time remaining on current deadline:** {remaining_str}\n"
                            f"No extension needed.",
                            mention_author=False
                        )
                    except discord.HTTPException:
                        pass
                    del self._awaiting_bct_date[message.author.id]
                    return
                
                # Calculate hours to add
                hours_to_add = int((new_deadline - current_expires).total_seconds() / 3600) + 1
                
                # Extend the timer
                await self.unverified_system._db.set_bct_extension_applied(
                    str(message.guild.id), str(message.author.id), True
                )
                
                member = cast(discord.Member, message.author)
                updated_record = await self.unverified_system.extend_timer(
                    member=member,
                    additional_hours=hours_to_add,
                    trigger=f"BCT scheduled for {training_date.strftime('%m/%d/%Y')} (48h buffer added)"
                )
                
                if updated_record:
                    new_expires = _from_iso(updated_record["expires_at"])
                    try:
                        await message.reply(
                            f"Your verification deadline has been extended! "
                            f"**New deadline:** {discord.utils.format_dt(new_expires, style='F')} "
                            f"({discord.utils.format_dt(new_expires, style='R')}).\n\n"
                            f"If this extended time is not suitable for your situation, "
                            f"you may request a **BCT exemption** from a Drill Sergeant or S1 personnel.",
                            mention_author=False
                        )
                    except discord.HTTPException:
                        pass
                    
                    # Audit log the BCT extension
                    await self._send_bct_extension_audit_log(
                        member=member,
                        guild=message.guild,
                        training_date=training_date,
                        new_deadline=new_expires,
                        hours_added=hours_to_add
                    )
                else:
                    try:
                        await message.reply(
                            "Failed to extend timer. Please contact staff.",
                            mention_author=False
                        )
                    except discord.HTTPException:
                        pass
                
                del self._awaiting_bct_date[message.author.id]
                return

    async def _send_bct_extension_audit_log(
        self,
        member: discord.Member,
        guild: discord.Guild,
        training_date: datetime,
        new_deadline: datetime,
        hours_added: int,
    ) -> None:
        """Send audit log for BCT deadline extension."""
        from .config import SETTINGS
        channel_id = SETTINGS.audit_log_channel_id
        if not channel_id:
            return
        ch = await _get_audit_channel(self, channel_id)
        if ch is None:
            return

        now_ts = discord.utils.format_dt(utc_now(), style="F")
        training_ts = discord.utils.format_dt(training_date, style="F")
        new_deadline_ts = discord.utils.format_dt(new_deadline, style="F")
        new_deadline_rel = discord.utils.format_dt(new_deadline, style="R")

        container = cast(
            discord.ui.Container[Any],
            discord.ui.Container(accent_colour=0x2ECC71),
        )
        container.add_item(discord.ui.TextDisplay("## 📅 BCT Deadline Extension Granted"))
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(
            f"**User:** {member.mention} (`{member.id}`)\n"
            f"**Username:** {member.name}\n"
            f"**Server:** {guild.name} (`{guild.id}`)\n"
            f"**Training Date:** {training_ts}\n"
            f"**New Verification Deadline:** {new_deadline_ts} ({new_deadline_rel})\n"
            f"**Hours Added:** {hours_added} hour(s)\n"
            f"**Trigger:** BCT scheduled — 48-hour buffer applied after training date"
        ))
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(
            "-# Extension granted via automated 5-hour reminder reply flow."
        ))
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(f"-# {now_ts}"))
        view = discord.ui.LayoutView()
        view.add_item(container)
        try:
            await ch.send(view=view)
        except discord.HTTPException as exc:
            LOGGER.warning("Failed to send BCT extension audit log: %s", exc)

    def build_event_view(self, event: dict[str, Any]) -> discord.ui.View | discord.ui.LayoutView:
        if get_template_style(event) == "v2":
            return EventSignupLayoutView(self, event)
        return EventSignupView(self, event)

    def build_standard_event_view(self, event: dict[str, Any]) -> EventSignupView:
        return EventSignupView(self, event)

    def build_v2_event_view(self, event: dict[str, Any]) -> EventSignupLayoutView:
        return EventSignupLayoutView(self, event)

    async def announce_creator_access_granted(
        self, guild: discord.Guild, user_id: str
    ) -> tuple[bool, str | None]:
        guild_config = await self.storage.ensure_guild(str(guild.id), guild.name)
        configured_channel_id = cast(str | None, guild_config.get("creator_access_announcement_channel_id"))
        if not configured_channel_id:
            LOGGER.info("Creator access announcement channel is not configured for guild %s", guild.id)
            return False, None

        try:
            channel_id = int(configured_channel_id)
        except ValueError:
            LOGGER.warning(
                "Creator access announcement channel id %r is invalid in guild %s",
                configured_channel_id,
                guild.id,
            )
            return False, configured_channel_id

        channel = guild.get_channel(channel_id)
        if channel is None:
            try:
                channel = await guild.fetch_channel(channel_id)
            except (discord.HTTPException, discord.Forbidden, ValueError):
                LOGGER.warning(
                    "Creator access announcement channel %s is unavailable in guild %s",
                    configured_channel_id,
                    guild.id,
                )
                return False, configured_channel_id

        if not isinstance(channel, discord.TextChannel) or channel.type not in {
            discord.ChannelType.text,
            discord.ChannelType.news,
        }:
            LOGGER.warning(
                "Creator access announcement channel %s is not a text/news channel in guild %s",
                configured_channel_id,
                guild.id,
            )
            return False, configured_channel_id

        perms = channel.permissions_for(guild.me)
        if not perms.send_messages:
            LOGGER.warning(
                "Missing Send Messages in channel %s for creator access announcement in guild %s",
                configured_channel_id,
                guild.id,
            )
            return False, configured_channel_id

        variant_message = random.choice(CREATOR_ACCESS_GRANT_MESSAGES)
        try:
            await cast(Any, channel).send(
                content=f"<@{user_id}>",
                view=CreatorAccessGrantedLayoutView(user_id, variant_message),
                allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
            )
            return True, configured_channel_id
        except (discord.HTTPException, discord.Forbidden):
            LOGGER.warning(
                "Failed to post creator access announcement for user %s in guild %s",
                user_id,
                guild.id,
            )
            return False, configured_channel_id

    async def publish_event(self, event: dict[str, Any], channel: discord.TextChannel) -> discord.Message:
        content = f"<@&{event['ping_role_id']}>" if event["ping_role_id"] else None
        if get_template_style(event) == "v2":
            view = self.build_v2_event_view(event)
            if content:
                await cast(Any, channel).send(
                    content=content,
                    allowed_mentions=discord.AllowedMentions(users=False, roles=True, everyone=False),
                )
            message = cast(discord.Message, await cast(Any, channel).send(view=view))
        else:
            view = self.build_standard_event_view(event)
            message = await channel.send(content=content, embed=build_event_embed(event), view=view)

        await self.storage.set_event_message_id(event["id"], str(message.id))
        if get_template_style(event) == "v2":
            self.add_view(self.build_v2_event_view({**event, "message_id": str(message.id)}), message_id=message.id)
        else:
            self.add_view(self.build_standard_event_view({**event, "message_id": str(message.id)}), message_id=message.id)
        return message

    async def delete_event_post(self, event: Mapping[str, Any]) -> bool:
        message_id = event.get("message_id")
        channel_id = event.get("channel_id")
        if not message_id or not channel_id:
            return False

        channel = self.get_channel(int(channel_id))
        if channel is None:
            try:
                channel = await self.fetch_channel(int(channel_id))
            except (ValueError, discord.HTTPException):
                return False
        if not isinstance(channel, discord.TextChannel):
            return False

        try:
            message = await channel.fetch_message(int(message_id))
            await message.delete()
            return True
        except (ValueError, discord.HTTPException):
            return False


    async def _register_commands(self) -> None:
        self.tree.clear_commands(guild=None)
        @self.tree.command(name="ping", description="Check whether the bot is online")
        async def ping_command(interaction: discord.Interaction) -> None:
            await interaction.response.send_message("pong", ephemeral=True)

        website_group = app_commands.Group(
            name="website",
            description="Generate a community website for this Discord server",
        )

        @website_group.command(name="build", description="Generate a community website page for this server")
        async def website_build(interaction: discord.Interaction) -> None:
            if not await require_manage_guild(interaction):
                return
            if interaction.guild is None:
                await interaction.response.send_message("This command can only be used inside a server.", ephemeral=True)
                return
            try:
                stats = await DiscordStatsCollector.collect(interaction.guild)
                members = DiscordStatsCollector.collect_members(interaction.guild)
                channels = DiscordStatsCollector.collect_channels(interaction.guild)
                path = self.website_builder.write_community_page(
                    str(interaction.guild.id),
                    stats=stats,
                    members=members,
                    channels=channels,
                )
            except Exception as exc:
                await report_command_error(interaction, exc, logger=LOGGER, scope="website build")
                await interaction.response.send_message(
                    "Website generation failed and has been logged for review.",
                    ephemeral=True,
                )
                return
            await interaction.response.defer(ephemeral=True)
            try:
                with open(path, "rb") as file_handle:
                    await interaction.followup.send(
                        "Generated community page for your server.",
                        file=discord.File(file_handle, filename="community.html"),
                    )
            except (discord.HTTPException, OSError) as exc:
                LOGGER.warning("Could not attach website page: %s", exc)
                await interaction.followup.send("Website page generated, but could not be attached.", ephemeral=True)

        event_group = app_commands.Group(name="event", description="Event scheduling commands")

        @event_group.command(name="create", description="Create a scheduled event using the draft editor")
        async def create_event(
            interaction: discord.Interaction,
        ) -> None:
            if interaction.guild is None or interaction.guild_id is None:
                await interaction.response.send_message("This command can only be used inside a server.", ephemeral=True)
                return
            guild_config = await self.storage.ensure_guild(str(interaction.guild_id), interaction.guild.name)
            if not await require_event_admin(self.storage, interaction):
                member = interaction.user if isinstance(interaction.user, discord.Member) else interaction.guild.get_member(interaction.user.id)
                if member is None:
                    await interaction.response.send_message("Unable to resolve your guild membership.", ephemeral=True)
                    return
                creator_roles = guild_config["creator_role_ids"]
                creator_users = guild_config["creator_user_ids"]
                has_creator_role = any(str(role.id) in creator_roles for role in member.roles)
                has_creator_user = str(member.id) in creator_users
                if (creator_roles or creator_users) and not (has_creator_role or has_creator_user):
                    await interaction.response.send_message("You are not allowed to create events in this server.", ephemeral=True)
                    return
            local_zone = ZoneInfo(guild_config["timezone"])
            now_local = utc_now().astimezone(local_zone)
            default_local = (now_local + timedelta(days=1)).replace(hour=20, minute=0, second=0, microsecond=0)
            event_date = default_local.astimezone(timezone.utc)

            template_record = await self.storage.get_template(str(interaction.guild_id))
            if template_record is None:
                await interaction.response.send_message("No template is available for this guild.", ephemeral=True)
                return

            initial_channel = interaction.channel
            selected_channel_id = initial_channel.id if isinstance(initial_channel, discord.TextChannel) else None
            draft = EventDraft(
                guild_id=str(interaction.guild_id),
                guild_name=interaction.guild.name,
                creator_id=str(interaction.user.id),
                timezone_name=guild_config["timezone"],
                title="",
                description=None,
                image_url=None,
                event_date=event_date,
                duration=120,
                max_participants=None,
                ping_role_id=None,
                allowed_role_id=None,
                close_at=None,
                template_name=str(template_record["name"]),
                template_display_style=str(template_record.get("display_style", "buttons")),
                template_accent_colour=template_record.get("accent_colour"),
                template_options=clone_template_options(cast(list[dict[str, Any]], template_record.get("options") or [])),
                reminders=guild_config["default_reminders"] or DEFAULT_REMINDERS,
                recurrence=None,
                selected_channel_id=selected_channel_id,
            )
            templates = await self.storage.list_templates(str(interaction.guild_id))
            templates = _filter_templates_for_viewer(templates, str(interaction.user.id))
            editor_view = DraftEventEditorView(self, draft, templates)
            await interaction.response.send_message(ephemeral=True, **editor_view.build_message_kwargs())
            editor_view.message = await interaction.original_response()

        @event_group.command(name="delete", description="Delete an event by its unique event ID")
        @app_commands.describe(event_id="Full event ID or a unique ID prefix shown on the event")
        async def delete_event(interaction: discord.Interaction, event_id: str) -> None:
            if interaction.guild is None or interaction.guild_id is None:
                await interaction.response.send_message("This command can only be used inside a server.", ephemeral=True)
                return

            event = None
            try:
                event = await self.storage.get_event_by_identifier(str(interaction.guild_id), event_id)
            except ValueError as exc:
                await report_command_error(interaction, exc, logger=LOGGER, scope="event delete")
                await interaction.response.send_message(
                    "An error occurred and has been logged for review. "
                    "If this keeps happening, please report this to my Developers.",
                    ephemeral=True,
                )
                return

            if event is None:
                await interaction.response.send_message("No event was found for that ID.", ephemeral=True)
                return

            if not await require_event_admin(self.storage, interaction):
                if str(interaction.user.id) != event["creator_id"]:
                    await interaction.response.send_message(
                        "Only the event creator, Event Administrator, or Event Host can delete this event.",
                        ephemeral=True,
                    )
                    return

            await interaction.response.defer(ephemeral=True, thinking=True)
            deleted_message = await self.delete_event_post(event)
            await self.storage.delete_event(event["id"])

            details = "The event post was deleted." if deleted_message else "The database record was deleted, but the event post was already missing or inaccessible."
            await interaction.followup.send(
                f"Deleted event `{event['title']}` with ID `{event['id']}`. {details}",
                ephemeral=True,
            )

        @delete_event.autocomplete("event_id")
        async def delete_event_autocomplete(
            interaction: discord.Interaction,
            current: str,
        ) -> list[app_commands.Choice[str]]:
            if interaction.guild_id is None:
                return []
            events = await self.storage.list_recent_events_for_lookup(
                str(interaction.guild_id),
                query=current,
            )
            choices: list[app_commands.Choice[str]] = []
            for event in events:
                label = f"[{short_event_id(event['id'])}] {event['title']} ({str(event['status']).replace('_', ' ').title()})"
                if len(label) > 100:
                    label = f"{label[:97]}..."
                choices.append(app_commands.Choice(name=label, value=str(event["id"])))
            return choices

        @event_group.command(name="view", description="Show your events, calendar, or participation stats")
        @app_commands.describe(mode="Which event view to display")
        @app_commands.choices(mode=[
            app_commands.Choice(name="my", value="my"),
            app_commands.Choice(name="calendar", value="calendar"),
            app_commands.Choice(name="stats", value="stats"),
        ])
        async def event_view(interaction: discord.Interaction, mode: app_commands.Choice[str]) -> None:
            if interaction.guild is None or interaction.guild_id is None:
                await interaction.response.send_message("This command can only be used inside a server.", ephemeral=True)
                return

            if mode.value == "my":
                events = await self.storage.list_events(
                    str(interaction.guild_id),
                    statuses=[STATUS_OPEN, STATUS_CLOSED],
                    from_date=utc_now(),
                    limit=50,
                )
                relevant: list[dict[str, Any]] = []
                for event in events:
                    for participant in event["participants"]:
                        if participant["user_id"] == str(interaction.user.id):
                            relevant.append(event)
                            break
                if not relevant:
                    await interaction.response.send_message("You are not signed up for any upcoming events.", ephemeral=True)
                    return
                lines: list[str] = []
                for event in relevant[:10]:
                    signup = next(participant for participant in event["participants"] if participant["user_id"] == str(interaction.user.id))
                    lines.append(
                        f"• [{short_event_id(event['id'])}] {event['title']} — {discord.utils.format_dt(event['event_date'], style='R')} — {signup['option_label']}"
                    )
                await interaction.response.send_message("\n".join(lines), ephemeral=True)
                return

            if mode.value == "calendar":
                now = utc_now()
                active_events = await self.storage.list_events(
                    str(interaction.guild_id),
                    statuses=[STATUS_OPEN, STATUS_CLOSED],
                    limit=40,
                )
                concluded_events = await self.storage.list_recent_concluded_events(
                    str(interaction.guild_id),
                    limit=MAX_CONCLUDED_EVENTS,
                )

                ongoing_events = [event for event in active_events if is_ongoing_event(event, now)]
                ongoing_events.sort(key=lambda event: cast(datetime, event["event_date"]), reverse=True)

                planned_events = [event for event in active_events if not is_ongoing_event(event, now)]
                planned_events.sort(key=lambda event: cast(datetime, event["event_date"]))

                await interaction.response.send_message(
                    view=EventDirectoryLayoutView(
                        ongoing_events[:10],
                        planned_events[:10],
                        concluded_events,
                    ),
                    ephemeral=True,
                )
                return

            all_stats = await self.storage.get_all_stats(str(interaction.guild_id))
            embed = build_stats_embed(interaction.guild.name, all_stats[:10])
            if not all_stats:
                await interaction.response.send_message(embed=embed, ephemeral=True)
                return
            file_bytes = build_stats_csv(all_stats)
            stats_file = discord.File(io.BytesIO(file_bytes), filename="stats.csv")
            await interaction.response.send_message(embed=embed, file=stats_file, ephemeral=True)

        @event_group.command(name="config", description="Configure event timezone, channels, and posting rules")
        @app_commands.describe(
            action="Which configuration area to update",
            value="Timezone name when action is timezone",
            type="Configured channel type when action is channel",
            channel="Channel used by channel and allowed-channel actions",
            channel_action="Add/remove/clear action for allowed-channel",
        )
        @app_commands.choices(
            action=[
                app_commands.Choice(name="timezone", value="timezone"),
                app_commands.Choice(name="channel", value="channel"),
                app_commands.Choice(name="allowed-channel", value="allowed-channel"),
            ],
            type=[
                app_commands.Choice(name="summary", value="summary"),
                app_commands.Choice(name="stats", value="stats"),
                app_commands.Choice(name="creator-announcement", value="creator-announcement"),
            ],
            channel_action=[
                app_commands.Choice(name="add", value="add"),
                app_commands.Choice(name="remove", value="remove"),
                app_commands.Choice(name="clear", value="clear"),
            ],
        )
        async def event_config(
            interaction: discord.Interaction,
            action: app_commands.Choice[str],
            value: str | None = None,
            type: app_commands.Choice[str] | None = None,
            channel: discord.TextChannel | None = None,
            channel_action: app_commands.Choice[str] | None = None,
        ) -> None:
            if not await require_event_admin(self.storage, interaction):
                return
            if interaction.guild is None or interaction.guild_id is None:
                await interaction.response.send_message("This command can only be used inside a server.", ephemeral=True)
                return

            await self.storage.ensure_guild(str(interaction.guild_id), interaction.guild.name)

            if action.value == "timezone":
                if value is None or not value.strip():
                    await interaction.response.send_message("Provide a timezone value. Example: America/New_York", ephemeral=True)
                    return
                try:
                    ZoneInfo(value)
                except Exception as exc:
                    await report_command_error(interaction, exc, logger=LOGGER, scope="event config")
                    await interaction.response.send_message(
                        "An error occurred and has been logged for review. "
                        "If this keeps happening, please report this to my Developers.",
                        ephemeral=True,
                    )
                    return
                await self.storage.update_guild_setting(str(interaction.guild_id), "timezone", value)
                await interaction.response.send_message(f"Timezone updated to {value}.", ephemeral=True)
                return

            if action.value == "channel":
                if type is None:
                    await interaction.response.send_message("Provide a channel type (summary, stats, or creator-announcement).", ephemeral=True)
                    return
                if type.value == "summary":
                    if channel is None:
                        await interaction.response.send_message("Provide a channel to set as the summary channel.", ephemeral=True)
                        return
                    await self.storage.update_guild_setting(str(interaction.guild_id), "summary_channel_id", str(channel.id))
                    await interaction.response.send_message(f"Summary channel set to {channel.mention}.", ephemeral=True)
                    return
                if type.value == "stats":
                    if channel is None:
                        await interaction.response.send_message("Provide a channel to set as the stats channel.", ephemeral=True)
                        return
                    await self.storage.update_guild_setting(str(interaction.guild_id), "stats_channel_id", str(channel.id))
                    await interaction.response.send_message(f"Stats channel set to {channel.mention}.", ephemeral=True)
                    return
                if channel is None:
                    await self.storage.update_guild_setting(
                        str(interaction.guild_id),
                        "creator_access_announcement_channel_id",
                        None,
                    )
                    await interaction.response.send_message("Creator access announcement channel cleared.", ephemeral=True)
                    return
                if channel.type not in {discord.ChannelType.text, discord.ChannelType.news}:
                    await interaction.response.send_message(
                        "Use a text or announcement channel for creator access announcements.",
                        ephemeral=True,
                    )
                    return
                await self.storage.update_guild_setting(
                    str(interaction.guild_id),
                    "creator_access_announcement_channel_id",
                    str(channel.id),
                )
                await interaction.response.send_message(
                    f"Creator access announcement channel set to {channel.mention}.",
                    ephemeral=True,
                )
                return

            # action.value == "allowed-channel"
            if channel_action is None:
                await interaction.response.send_message("Provide a channel_action (add, remove, or clear).", ephemeral=True)
                return
            guild = await self.storage.ensure_guild(str(interaction.guild_id), interaction.guild.name)
            channel_ids = guild["allowed_channel_ids"]
            normalized = channel_action.value
            if normalized == "clear":
                channel_ids = []
            elif normalized == "add":
                if channel is None:
                    await interaction.response.send_message("Provide a channel to add.", ephemeral=True)
                    return
                if str(channel.id) not in channel_ids:
                    channel_ids.append(str(channel.id))
            elif normalized == "remove":
                if channel is None:
                    await interaction.response.send_message("Provide a channel to remove.", ephemeral=True)
                    return
                channel_ids = [channel_id for channel_id in channel_ids if channel_id != str(channel.id)]
            await self.storage.update_guild_setting(str(interaction.guild_id), "allowed_channel_ids", ",".join(channel_ids))
            await interaction.response.send_message("Allowed channel rules updated.", ephemeral=True)

        self.tree.add_command(event_group)

        # ── /blacklist unified command ────────────────────────────────────────

        async def _blacklist_target_id_autocomplete(
            interaction: discord.Interaction,
            current: str,
        ) -> list[app_commands.Choice[str]]:
            if interaction.guild_id is None:
                return []
            selected_type = getattr(interaction.namespace, "target_type", None)
            selected_value = getattr(selected_type, "value", selected_type)
            if selected_value != "unit":
                return []
            unit_ids = await self.blacklist_db.list_known_unit_ids(str(interaction.guild_id), current)
            current_value = current.strip()
            if current_value and current_value not in unit_ids:
                unit_ids = [current_value, *unit_ids]
            choices: list[app_commands.Choice[str]] = []
            for unit_id in unit_ids[:25]:
                label = unit_id
                if interaction.guild is not None and unit_id == str(interaction.guild.id):
                    label = f"{interaction.guild.name} ({unit_id})"
                choices.append(app_commands.Choice(name=label[:100], value=unit_id))
            return choices

        async def _resolve_blacklisted_user_details(
            target_id: str,
            interaction: discord.Interaction,
        ) -> tuple[str, str]:
            if not target_id.isdigit():
                return "", ""
            member = interaction.guild.get_member(int(target_id)) if interaction.guild else None
            if member is not None:
                return member.name, member.display_name
            try:
                user = await self.fetch_user(int(target_id))
            except (discord.HTTPException, ValueError):
                return "", ""
            display_name = user.display_name if hasattr(user, "display_name") else (user.global_name or user.name)
            return user.name, display_name

        @self.tree.command(name="blacklist", description="Manage the server blacklist for users and units")
        @app_commands.describe(
            action="Which blacklist action to perform",
            target_type="Type to target (use Users/Units for list filters, All for list-all)",
            target_id="Discord user ID (user) or unit guild ID (unit)",
            reason="Optional reason (used for add)",
            appealability="Used when adding users",
        )
        @app_commands.choices(action=[
            app_commands.Choice(name="Add", value="add"),
            app_commands.Choice(name="Remove", value="remove"),
            app_commands.Choice(name="Check", value="check"),
            app_commands.Choice(name="List", value="list"),
        ], target_type=[
            app_commands.Choice(name="All", value="all"),
            app_commands.Choice(name="User", value="user"),
            app_commands.Choice(name="Unit", value="unit"),
        ], appealability=[
            app_commands.Choice(name="Appealable", value="Appealable"),
            app_commands.Choice(name="Unappealable", value="Unappealable"),
        ])
        @app_commands.autocomplete(target_id=_blacklist_target_id_autocomplete)
        async def blacklist_command(
            interaction: discord.Interaction,
            action: app_commands.Choice[str],
            target_type: app_commands.Choice[str] | None = None,
            target_id: str | None = None,
            reason: str | None = None,
            appealability: app_commands.Choice[str] | None = None,
        ) -> None:
            if not is_server_administrator(interaction):
                await interaction.response.send_message("This command is restricted to Server Administrators only.", ephemeral=True)
                return
            if interaction.guild_id is None:
                await interaction.response.send_message("This command can only be used inside a server.", ephemeral=True)
                return
            action_value = action.value
            target_value = target_type.value if target_type is not None else None
            cleaned_target_id = (target_id or "").strip()

            if action_value in {"add", "remove", "check"}:
                if target_value not in {"user", "unit"}:
                    await interaction.response.send_message(
                        "For add, remove, and check, target_type must be User or Unit.",
                        ephemeral=True,
                    )
                    return
                if not cleaned_target_id:
                    await interaction.response.send_message("Target ID cannot be empty.", ephemeral=True)
                    return

            target_label = cast(str, target_value).title() if target_value is not None else "Target"

            if action_value == "add":
                username = ""
                user_display_name = ""
                if target_value == "user":
                    username, user_display_name = await _resolve_blacklisted_user_details(cleaned_target_id, interaction)
                try:
                    entry = await self.blacklist_db.add(
                        guild_id=str(interaction.guild_id),
                        target_id=cleaned_target_id,
                        target_type=cast(str, target_value),
                        added_by_id=str(interaction.user.id),
                        added_by_name=interaction.user.display_name,
                        reason=reason,
                        username=username,
                        user_display_name=user_display_name,
                        appealability=(appealability.value if appealability else "Appealable"),
                    )
                except ValueError as exc:
                    await report_command_error(interaction, exc, logger=LOGGER, scope="blacklist")
                    await interaction.response.send_message(
                        "An error occurred and has been logged for review. "
                        "If this keeps happening, please report this to my Developers.",
                        ephemeral=True,
                    )
                    return
                reason_text = f"\nReason: {entry.reason}" if entry.reason else ""
                appealability_text = ""
                if target_value == "user":
                    appealability_text = f"\nAppealability: {appealability.value if appealability else 'Appealable'}"
                guild_name = interaction.guild.name if interaction.guild else "Unknown"
                await _send_audit_log(
                    self,
                    title="Blacklist Entry Added",
                    description=(
                        f"**Performed by:** {interaction.user.mention} (`{interaction.user.id}`)"
                        f" in **{guild_name}**\n"
                        f"**Type:** {entry.target_type.upper()}\n"
                        f"**Target ID:** `{entry.target_id}`"
                        + (f"\n**Reason:** {entry.reason}" if entry.reason else "")
                        + (appealability_text if target_value == "user" else "")
                    ),
                    color=0xE74C3C,
                )
                await interaction.response.send_message(
                    f"{target_label} `{cleaned_target_id}` has been added to the blacklist.{reason_text}{appealability_text}",
                    ephemeral=True,
                )
                return

            if action_value == "remove":
                removed = await self.blacklist_db.remove(
                    guild_id=str(interaction.guild_id),
                    target_id=cleaned_target_id,
                    target_type=cast(str, target_value),
                )
                guild_name = interaction.guild.name if interaction.guild else "Unknown"
                if removed:
                    await _send_audit_log(
                        self,
                        title="Blacklist Entry Removed",
                        description=(
                            f"**Performed by:** {interaction.user.mention} (`{interaction.user.id}`)"
                            f" in **{guild_name}**\n"
                            f"**Type:** {cast(str, target_value).upper()}\n"
                            f"**Target ID:** `{cleaned_target_id}`"
                        ),
                        color=0xE67E22,
                    )
                    await interaction.response.send_message(
                        f"{target_label} `{cleaned_target_id}` has been removed from the blacklist.",
                        ephemeral=True,
                    )
                else:
                    await interaction.response.send_message(
                        f"{target_label} `{cleaned_target_id}` was not found on the blacklist.",
                        ephemeral=True,
                    )
                return

            if action_value == "check":
                entry = await self.blacklist_db.get_entry(
                    guild_id=str(interaction.guild_id),
                    target_id=cleaned_target_id,
                    target_type=cast(str, target_value),
                )
                if entry is None:
                    await interaction.response.send_message(
                        f"{target_label} `{cleaned_target_id}` is **not** on the blacklist.",
                        ephemeral=True,
                    )
                    return

                reason_text = f"\nReason: {entry.reason}" if entry.reason else ""
                linked_users_text = ""
                if target_value == "unit":
                    linked_users = await self.blacklist_db.list_users_for_unit(
                        str(interaction.guild_id),
                        cleaned_target_id,
                    )
                    if linked_users:
                        preview = "\n".join(
                            f"- {(user.user_display_name or user.username or user.user_id)} (`{user.user_id}`)"
                            for user in linked_users[:10]
                        )
                        remaining = len(linked_users) - min(len(linked_users), 10)
                        more_suffix = f"\n- ...and {remaining} more" if remaining > 0 else ""
                        linked_users_text = f"\nLinked users: {len(linked_users)}\n{preview}{more_suffix}"
                    else:
                        linked_users_text = "\nLinked users: 0"
                await interaction.response.send_message(
                    f"{target_label} `{cleaned_target_id}` **is blacklisted**.\n"
                    f"Added by: {entry.added_by_name} on <t:{_iso_to_unix(entry.added_at)}:D>{reason_text}{linked_users_text}",
                    ephemeral=True,
                )
                return

            if action_value == "list":
                filter_type = None if (target_value is None or target_value == "all") else target_value
                await interaction.response.defer(ephemeral=True, thinking=True)
                total = await self.blacklist_db.count(
                    guild_id=str(interaction.guild_id),
                    target_type=filter_type,
                )
                entries = await self.blacklist_db.list_page(
                    guild_id=str(interaction.guild_id),
                    page=0,
                    target_type=filter_type,
                )
                if total == 0:
                    label = f"{target_value} " if target_value and target_value != "all" else ""
                    await interaction.followup.send(
                        f"No {label}entries are on the blacklist.",
                        ephemeral=True,
                    )
                    return
                view = BlacklistListView(
                    db=self.blacklist_db,
                    guild_id=str(interaction.guild_id),
                    entries=entries,
                    linked_users_by_unit=await self.blacklist_db.list_users_for_units(
                        str(interaction.guild_id),
                        [entry.target_id for entry in entries if entry.target_type == "unit"],
                    ),
                    page=0,
                    total=total,
                    target_type=filter_type,
                )
                await interaction.followup.send(view=view, ephemeral=True)
                return

            await interaction.response.send_message("Unsupported action.", ephemeral=True)

        # ── /link-blacklist command group ─────────────────────────────────────
        link_bl_group = app_commands.Group(
            name="link-blacklist",
            description="Manage the server link/domain blacklist",
        )

        async def _link_bl_add_handler(
            interaction: discord.Interaction,
            pattern: str,
            reason: str | None = None,
        ) -> None:
            if interaction.guild_id is None or interaction.guild is None:
                await interaction.response.send_message("Server only.", ephemeral=True)
                return
            member = interaction.user
            if not (
                isinstance(member, discord.Member) and member.guild_permissions.administrator
            ):
                await interaction.response.send_message(
                    "Only server administrators can manage the link blacklist.", ephemeral=True
                )
                return
            try:
                entry = await self.link_blacklist_db.add(
                    guild_id=str(interaction.guild_id),
                    pattern=pattern,
                    added_by_id=str(interaction.user.id),
                    added_by_name=interaction.user.display_name,
                    reason=reason,
                )
            except ValueError as exc:
                await report_command_error(interaction, exc, logger=LOGGER, scope="link-blacklist manage")
                await interaction.response.send_message(
                    "An error occurred and has been logged for review. "
                    "If this keeps happening, please report this to my Developers.",
                    ephemeral=True,
                )
                return
            reason_display = f"\nReason: {entry.reason}" if entry.reason else ""
            await _send_audit_log(
                self,
                title="Link Blacklist Entry Added",
                description=(
                    f"**Performed by:** {interaction.user.mention} (`{interaction.user.id}`)"
                    f" in **{interaction.guild.name}**\n"
                    f"**Pattern:** `{entry.pattern}`"
                    + (f"\n**Reason:** {entry.reason}" if entry.reason else "")
                ),
                color=0xE74C3C,
            )
            await interaction.response.send_message(
                f"✅ `{entry.pattern}` has been added to the link blacklist.{reason_display}",
                ephemeral=True,
            )

        async def _link_bl_remove_handler(
            interaction: discord.Interaction,
            pattern: str,
        ) -> None:
            if interaction.guild_id is None or interaction.guild is None:
                await interaction.response.send_message("Server only.", ephemeral=True)
                return
            member = interaction.user
            if not (
                isinstance(member, discord.Member) and member.guild_permissions.administrator
            ):
                await interaction.response.send_message(
                    "Only server administrators can manage the link blacklist.", ephemeral=True
                )
                return
            removed = await self.link_blacklist_db.remove(
                guild_id=str(interaction.guild_id),
                pattern=pattern,
            )
            if removed:
                await _send_audit_log(
                    self,
                    title="Link Blacklist Entry Removed",
                    description=(
                        f"**Performed by:** {interaction.user.mention} (`{interaction.user.id}`)"
                        f" in **{interaction.guild.name}**\n"
                        f"**Pattern:** `{pattern.strip().lower()}`"
                    ),
                    color=0xE67E22,
                )
                await interaction.response.send_message(
                    f"✅ `{pattern.strip().lower()}` has been removed from the link blacklist.",
                    ephemeral=True,
                )
            else:
                await interaction.response.send_message(
                    f"`{pattern.strip().lower()}` was not found in the link blacklist.",
                    ephemeral=True,
                )

        async def _link_bl_view_handler(interaction: discord.Interaction) -> None:
            if interaction.guild_id is None or interaction.guild is None:
                await interaction.response.send_message("Server only.", ephemeral=True)
                return
            member = interaction.user
            if not (
                isinstance(member, discord.Member) and member.guild_permissions.administrator
            ):
                await interaction.response.send_message(
                    "Only server administrators can view the link blacklist.", ephemeral=True
                )
                return
            await interaction.response.defer(ephemeral=True, thinking=True)
            total = await self.link_blacklist_db.count(str(interaction.guild_id))
            entries = await self.link_blacklist_db.list_page(str(interaction.guild_id), page=0)
            view = LinkBlacklistView(
                db=self.link_blacklist_db,
                guild_id=str(interaction.guild_id),
                entries=entries,
                page=0,
                total=total,
            )
            await interaction.followup.send(view=view, ephemeral=True)

        @link_bl_group.command(name="manage", description="Add, remove, or view link blacklist entries")
        @app_commands.describe(
            action="Which action to perform",
            pattern="Domain or URL fragment (required for add/remove)",
            reason="Optional reason (used for add)",
        )
        @app_commands.choices(action=[
            app_commands.Choice(name="Add", value="add"),
            app_commands.Choice(name="Remove", value="remove"),
            app_commands.Choice(name="View", value="view"),
        ])
        async def link_bl_manage(
            interaction: discord.Interaction,
            action: app_commands.Choice[str],
            pattern: str | None = None,
            reason: str | None = None,
        ) -> None:
            if action.value == "view":
                await _link_bl_view_handler(interaction)
                return
            if pattern is None or not pattern.strip():
                await interaction.response.send_message(
                    "Pattern is required for add and remove actions.",
                    ephemeral=True,
                )
                return
            if action.value == "add":
                await _link_bl_add_handler(interaction, pattern, reason)
                return
            await _link_bl_remove_handler(interaction, pattern)

        self.tree.add_command(link_bl_group)

        # ── /onboarding command group ────────────────────────────────────────
        verification_group = app_commands.Group(
            name="onboarding",
            description="Manage verification onboarding timers, exemptions, and status",
        )

        @verification_group.command(
            name="manual",
            description="Manually add or remove a member's onboarding verification timer",
        )
        @app_commands.describe(
            action="Whether to add or remove the member from verification tracking",
            user="The member to add or remove",
            reason="Optional reason",
        )
        @app_commands.choices(action=[
            app_commands.Choice(name="Add", value="add"),
            app_commands.Choice(name="Remove", value="remove"),
        ])
        async def verification_manual(
            interaction: discord.Interaction,
            action: app_commands.Choice[str],
            user: discord.Member,
            reason: str | None = None,
        ) -> None:
            if not is_server_administrator(interaction):
                await interaction.response.send_message("This command is restricted to Server Administrators only.", ephemeral=True)
                return
            if interaction.guild is None or interaction.guild_id is None:
                await interaction.response.send_message("This command can only be used inside a server.", ephemeral=True)
                return
            assert isinstance(interaction.user, discord.Member)

            if action.value == "add":
                record, timeout_hours, error = await self.unverified_system.manual_start_timer(
                    user,
                    interaction.user,
                )
                if error:
                    await interaction.response.send_message(error, ephemeral=True)
                    return
                if record is None or timeout_hours is None:
                    await interaction.response.send_message(
                        "Failed to start the verification timer due to an unexpected state.",
                        ephemeral=True,
                    )
                    return
                expires_at = datetime.fromisoformat(record["expires_at"])
                expires_abs = discord.utils.format_dt(expires_at, style="F")
                expires_rel = discord.utils.format_dt(expires_at, style="R")
                reason_text = f"\nReason: {reason}" if reason else ""
                await interaction.response.send_message(
                    f"✅ Started verification tracking for {user.mention}. "
                    f"Time limit: {timeout_hours} hour(s). "
                    f"Deadline: {expires_abs} ({expires_rel}).{reason_text}",
                    ephemeral=True,
                )
            else:
                removed = await self.unverified_system.manual_remove_timer(
                    user,
                    interaction.user,
                    reason=reason,
                )
                if not removed:
                    await interaction.response.send_message(
                        f"{user.mention} does not currently have an onboarding timer.",
                        ephemeral=True,
                    )
                    return
                reason_text = f" Reason: {reason}" if reason else ""
                await interaction.response.send_message(
                    f"🧹 Removed {user.mention} from onboarding verification tracking.{reason_text}",
                    ephemeral=True,
                )

        @verification_group.command(
            name="exempt",
            description="Manage onboarding verification exemptions and view exemption status",
        )
        @app_commands.describe(
            action="Which exemption action to perform",
            user="Target user for add/remove actions",
            reason="Optional reason (used for add)",
        )
        @app_commands.choices(action=[
            app_commands.Choice(name="Add", value="add"),
            app_commands.Choice(name="Remove", value="remove"),
            app_commands.Choice(name="List", value="list"),
        ])
        async def verification_exempt(
            interaction: discord.Interaction,
            action: app_commands.Choice[str],
            user: discord.User | None = None,
            reason: str | None = None,
        ) -> None:
            if not is_server_administrator(interaction):
                await interaction.response.send_message("This command is restricted to Server Administrators only.", ephemeral=True)
                return
            if interaction.guild is None or interaction.guild_id is None:
                await interaction.response.send_message("This command can only be used inside a server.", ephemeral=True)
                return

            if action.value == "add":
                if user is None:
                    await interaction.response.send_message(
                        "User is required for add action.",
                        ephemeral=True,
                    )
                    return
                added = await self.unverified_system._db.add_exemption(
                    str(interaction.guild_id),
                    str(user.id),
                    str(interaction.user.id),
                    reason,
                )
                if not added:
                    await interaction.response.send_message(
                        f"{user.mention} is already exempt from the auto-kick system.",
                        ephemeral=True,
                    )
                    return
                await self.unverified_system._db.remove(str(interaction.guild_id), str(user.id))
                assert isinstance(interaction.user, discord.Member)
                await self.unverified_system.send_exempt_audit_log(
                    user, interaction.guild, interaction.user, reason, removed=False,
                )
                reason_text = f"\nReason: {reason}" if reason else ""
                await interaction.response.send_message(
                    f"✅ {user.mention} has been exempted from the verification auto-kick system.{reason_text}",
                    ephemeral=True,
                )
                return

            if action.value == "remove":
                if user is None:
                    await interaction.response.send_message(
                        "User is required for remove action.",
                        ephemeral=True,
                    )
                    return
                removed = await self.unverified_system._db.remove_exemption(
                    str(interaction.guild_id), str(user.id),
                )
                if not removed:
                    await interaction.response.send_message(
                        f"{user.mention} does not have an active exemption.",
                        ephemeral=True,
                    )
                    return
                assert isinstance(interaction.user, discord.Member)
                await self.unverified_system.send_exempt_audit_log(
                    user, interaction.guild, interaction.user, None, removed=True,
                )
                await interaction.response.send_message(
                    f"🔓 {user.mention}'s exemption has been removed. "
                    "They will be subject to verification auto-kick rules again.",
                    ephemeral=True,
                )
                return

            now = datetime.now(timezone.utc)
            exemptions = await self.unverified_system._db.list_exemptions(str(interaction.guild_id))
            pending = await self.unverified_system._db.list_pending(str(interaction.guild_id))

            # ── Active Timers container ───────────────────────────────────────
            timer_container = cast(
                discord.ui.Container[Any],
                discord.ui.Container(accent_colour=0xF0A500),
            )
            timer_container.add_item(discord.ui.TextDisplay(f"## ⏱️ Active Onboarding Timers ({len(pending)})"))
            timer_container.add_item(discord.ui.Separator())
            if not pending:
                timer_container.add_item(discord.ui.TextDisplay("No members are currently on a verification timer."))
            else:
                for row in pending:
                    expires_dt = datetime.fromisoformat(row["expires_at"])
                    remaining_seconds = max(0, int((expires_dt - now).total_seconds()))
                    remaining_hours, rem = divmod(remaining_seconds, 3600)
                    remaining_minutes = rem // 60
                    remaining_text = f"{remaining_hours}h {remaining_minutes:02d}m"
                    expires_abs = discord.utils.format_dt(expires_dt, style="F")
                    expires_rel = discord.utils.format_dt(expires_dt, style="R")
                    timer_container.add_item(discord.ui.TextDisplay(
                        f"<@{row['user_id']}> (`{row['user_id']}`)\n"
                        f"⏳ **{remaining_text} remaining** — deadline {expires_abs} ({expires_rel})"
                    ))
            timer_container.add_item(discord.ui.Separator())
            timer_container.add_item(discord.ui.TextDisplay(
                f"-# {discord.utils.format_dt(now, style='F')}"
            ))

            # ── Exemptions container ──────────────────────────────────────────
            exempt_container = cast(
                discord.ui.Container[Any],
                discord.ui.Container(accent_colour=0x2ECC71),
            )
            exempt_container.add_item(discord.ui.TextDisplay(f"## ✅ Verification Exemptions ({len(exemptions)})"))
            exempt_container.add_item(discord.ui.Separator())
            if not exemptions:
                exempt_container.add_item(discord.ui.TextDisplay("No members are currently exempt."))
            else:
                for ex in exemptions:
                    ts = discord.utils.format_dt(datetime.fromisoformat(ex["exempted_at"]), style="d")
                    reason_part = f"\n**Reason:** {ex['reason']}" if ex.get("reason") else ""
                    exempt_container.add_item(discord.ui.TextDisplay(
                        f"<@{ex['user_id']}> (`{ex['user_id']}`)\n"
                        f"Exempted {ts} by <@{ex['exempted_by']}>{reason_part}"
                    ))

            view = discord.ui.LayoutView()
            view.add_item(timer_container)
            view.add_item(exempt_container)
            await interaction.response.send_message(view=cast(Any, view), ephemeral=True)

        self.tree.add_command(verification_group)

        try:
            register_loa_commands(self, self.loa_system._db)
        except Exception as exc:
            LOGGER.exception("LOA COMMAND REGISTRATION FAILED: %s", exc)
            raise

    async def _load_persistent_views(self) -> None:
        events = await self.storage.list_events_with_messages()
        for event in events:
            if not event["message_id"]:
                continue
            try:
                if get_template_style(event) == "v2":
                    self.add_view(self.build_v2_event_view(event), message_id=int(event["message_id"]))
                else:
                    self.add_view(self.build_standard_event_view(event), message_id=int(event["message_id"]))
            except ValueError:
                LOGGER.warning("Skipping persistent view for event %s due to invalid message id", event["id"])

    async def refresh_event_message(self, event: dict[str, Any]) -> None:
        if not event.get("message_id"):
            return
        channel = self.get_channel(int(event["channel_id"]))
        if channel is None:
            try:
                channel = await self.fetch_channel(int(event["channel_id"]))
            except discord.HTTPException:
                return
        if not isinstance(channel, discord.TextChannel):
            return
        try:
            message = await channel.fetch_message(int(event["message_id"]))
        except discord.HTTPException:
            return
        if get_template_style(event) == "v2":
            view = self.build_v2_event_view(event)
            await message.edit(content=None, embed=None, attachments=[], view=view)
            self.add_view(view, message_id=message.id)
        else:
            view = self.build_standard_event_view(event)
            await message.edit(embed=build_event_embed(event), view=view)
            self.add_view(view, message_id=message.id)

    async def notify_promoted_user(self, user_id: str, event: dict[str, Any] | None) -> None:
        if event is None:
            return
        try:
            user = await self.fetch_user(int(user_id))
            await user.send(f"You have been promoted from the waitlist for {event['title']}.")
        except discord.HTTPException:
            LOGGER.warning("Failed to DM promoted user %s", user_id)

    @tasks.loop(minutes=1)
    async def scheduler_loop(self) -> None:

        reminders = await self.storage.get_due_reminders()
        for reminder in reminders:
            event = reminder["event"]
            channel = self.get_channel(int(event["channel_id"]))
            if channel is None:
                try:
                    channel = await self.fetch_channel(int(event["channel_id"]))
                except discord.HTTPException:
                    channel = None
            if isinstance(channel, discord.TextChannel):
                mentions = " ".join(
                    f"<@{participant['user_id']}>"
                    for participant in event["participants"]
                    if not participant["is_waitlisted"]
                )
                await channel.send(content=mentions or None, embed=build_reminder_embed(event, reminder["minutes_before"]))
            await self.storage.mark_reminder_sent(reminder["id"])

        closures = await self.storage.get_due_closures()
        for event in closures:
            await self.storage.close_event(event["id"])
            updated = await self.storage.get_event(event["id"])
            if updated is not None:
                await self.refresh_event_message(updated)

        summaries = await self.storage.get_due_summaries()
        for event in summaries:
            guild = self.get_guild(int(event["guild_id"]))
            guild_config = await self.storage.get_guild(event["guild_id"])
            target_channel = None
            if guild and guild_config and guild_config.get("summary_channel_id"):
                target_channel = guild.get_channel(int(guild_config["summary_channel_id"]))
            if target_channel is None and guild:
                target_channel = guild.get_channel(int(event["channel_id"]))
            if isinstance(target_channel, discord.TextChannel):
                await target_channel.send(embed=build_summary_embed(event))
            pruned_events = await self.storage.mark_summary_sent(event["id"])
            updated = await self.storage.get_event(event["id"])
            if updated is not None:
                await self.refresh_event_message(updated)
            for pruned_event in pruned_events:
                await self.delete_event_post(pruned_event)

        recurrences = await self.storage.get_due_recurrences()
        for recurrence in recurrences:
            new_event = await self.storage.generate_next_occurrence(recurrence["id"])
            if new_event is None:
                continue
            channel = self.get_channel(int(new_event["channel_id"]))
            if channel is None:
                try:
                    channel = await self.fetch_channel(int(new_event["channel_id"]))
                except discord.HTTPException:
                    channel = None
            if isinstance(channel, discord.TextChannel):
                await self.publish_event(new_event, channel)

        await self.storage.cleanup_old_events()

    @tasks.loop(minutes=5)
    async def unverified_kick_loop(self) -> None:
        await self.unverified_system.remove_stale_timers(trigger="Periodic verification timer audit")
        await self.unverified_system.send_five_hour_reminders()
        await self.unverified_system.check_expired()

    @tasks.loop(minutes=5)
    async def loa_check_loop(self) -> None:
        await self.loa_system.check_expired()

    @tasks.loop(minutes=5)
    async def rotate_presence_loop(self) -> None:
        if not self.is_ready() or self.user is None:
            return
        await self._update_random_presence()

    @tasks.loop(minutes=5)
    async def update_status_notice_loop(self) -> None:
        msg = self._status_notice_message
        if msg is None:
            return
        view = self._build_status_notice_content(last_updated_at=utc_now())
        try:
            await msg.edit(view=view)
        except discord.HTTPException:
            self._status_notice_message = None
            self.update_status_notice_loop.cancel()

    @tasks.loop(seconds=30.0)
    async def gateway_health_loop(self) -> None:
        """Monitor gateway latency and emit security alerts on threshold breach."""
        if not self.is_ready():
            return
        latency = self.latency
        self.event_bus.record_latency(latency)
        if latency is None or not SETTINGS.moderation_enabled:
            return
        latency_ms = latency * 1000.0
        if latency_ms <= SETTINGS.gateway_latency_alert_ms:
            self._latency_alerted_at = None
            return
        now = utc_now()
        if self._latency_alerted_at is not None and (now - self._latency_alerted_at).total_seconds() < 300:
            return
        self._latency_alerted_at = now
        await self.event_bus.record_security(SecurityEvent(
            kind="gateway.latency_alert",
            guild_id="*",
            actor_id=None,
            target_id=None,
            severity="warning",
            summary=f"Gateway latency {latency_ms:.0f}ms exceeds the {SETTINGS.gateway_latency_alert_ms}ms alert threshold.",
            metadata={"latency_ms": round(latency_ms, 2)},
        ))

    @gateway_health_loop.before_loop
    async def before_gateway_health_loop(self) -> None:
        await self.wait_until_ready()

    @update_status_notice_loop.before_loop
    async def before_update_status_notice_loop(self) -> None:
        await self.wait_until_ready()

    @scheduler_loop.before_loop
    async def before_scheduler_loop(self) -> None:
        await self.wait_until_ready()

    @unverified_kick_loop.before_loop
    async def before_unverified_kick_loop(self) -> None:
        await self.wait_until_ready()

    @loa_check_loop.before_loop
    async def before_loa_check_loop(self) -> None:
        await self.wait_until_ready()

    @rotate_presence_loop.before_loop
    async def before_rotate_presence_loop(self) -> None:
        await self.wait_until_ready()


async def run_bot() -> None:
    db_paths = prepare_database_paths(SETTINGS.database_path)
    storage = Storage(str(db_paths["general"]))
    blacklist_db = BlacklistDatabase(str(db_paths["blacklists"]))
    bot = SchedulerBot(storage, blacklist_db, db_paths)
    async with bot:
        await bot.start(SETTINGS.token)
