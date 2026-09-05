from __future__ import annotations

import asyncio
import json
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, cast
from uuid import uuid4
import sqlite3

from .config import SETTINGS
from . import constants as bot_constants
from .constants import DEFAULT_REMINDERS, DEFAULT_TEMPLATES, STATUS_CANCELLED, STATUS_CLOSED, STATUS_COMPLETED, STATUS_OPEN


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def to_iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def from_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def csv_to_list(value: str | None) -> list[str]:
    if not value:
        return []
    return [item for item in value.split(",") if item]


def list_to_csv(value: list[str]) -> str:
    return ",".join(item for item in value if item)


def parse_int_list(value: str | None) -> list[int]:
    if not value:
        return []
    result: list[int] = []
    for part in value.split(","):
        part = part.strip()
        if part:
            result.append(int(part))
    return result


def int_list_to_csv(values: list[int]) -> str:
    return ",".join(str(value) for value in values)


@dataclass(slots=True)
class RegistrationResult:
    action: str
    waitlist_pos: int | None = None
    promoted_user_id: str | None = None


class Storage:
    def __init__(self, path: str) -> None:
        self._connection = sqlite3.connect(path, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys = ON")
        self._lock = asyncio.Lock()

    async def setup(self) -> None:
        async with self._lock:
            self._connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS guilds (
                    id TEXT PRIMARY KEY,
                    name TEXT,
                    locale TEXT NOT NULL,
                    timezone TEXT NOT NULL,
                    default_reminders TEXT NOT NULL,
                    summary_channel_id TEXT,
                    stats_channel_id TEXT,
                    creator_access_announcement_channel_id TEXT,
                    allowed_channel_ids TEXT NOT NULL DEFAULT '',
                    creator_role_ids TEXT NOT NULL DEFAULT '',
                    creator_user_ids TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS templates (
                    id TEXT PRIMARY KEY,
                    guild_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    display_style TEXT NOT NULL DEFAULT 'buttons',
                    accent_colour INTEGER,
                    is_default INTEGER NOT NULL DEFAULT 0,
                    is_prefab INTEGER NOT NULL DEFAULT 0,
                    is_hidden INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(guild_id, name),
                    FOREIGN KEY(guild_id) REFERENCES guilds(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS template_options (
                    id TEXT PRIMARY KEY,
                    template_id TEXT NOT NULL,
                    emoji TEXT NOT NULL,
                    label TEXT NOT NULL,
                    max_slots INTEGER,
                    sort_order INTEGER NOT NULL,
                    category TEXT NOT NULL,
                    FOREIGN KEY(template_id) REFERENCES templates(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS template_share_codes (
                    code TEXT PRIMARY KEY,
                    guild_id TEXT NOT NULL,
                    creator_id TEXT NOT NULL,
                    template_data TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    used INTEGER NOT NULL DEFAULT 0,
                    used_by_id TEXT,
                    used_at TEXT
                );

                CREATE TABLE IF NOT EXISTS events (
                    id TEXT PRIMARY KEY,
                    guild_id TEXT NOT NULL,
                    template_id TEXT,
                    channel_id TEXT NOT NULL,
                    message_id TEXT,
                    creator_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    description TEXT,
                    image_url TEXT,
                    event_date TEXT NOT NULL,
                    duration INTEGER,
                    max_participants INTEGER,
                    ping_role_id TEXT,
                    allowed_role_id TEXT,
                    close_at TEXT,
                    status TEXT NOT NULL,
                    summary_sent INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(guild_id) REFERENCES guilds(id) ON DELETE CASCADE,
                    FOREIGN KEY(template_id) REFERENCES templates(id) ON DELETE SET NULL
                );

                CREATE TABLE IF NOT EXISTS participants (
                    id TEXT PRIMARY KEY,
                    event_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    user_name TEXT NOT NULL,
                    option_emoji TEXT NOT NULL,
                    option_label TEXT NOT NULL,
                    is_waitlisted INTEGER NOT NULL DEFAULT 0,
                    waitlist_pos INTEGER,
                    joined_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(event_id, user_id),
                    FOREIGN KEY(event_id) REFERENCES events(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS reminders (
                    id TEXT PRIMARY KEY,
                    event_id TEXT NOT NULL,
                    minutes_before INTEGER NOT NULL,
                    scheduled_at TEXT NOT NULL,
                    sent INTEGER NOT NULL DEFAULT 0,
                    FOREIGN KEY(event_id) REFERENCES events(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS recurrences (
                    id TEXT PRIMARY KEY,
                    event_id TEXT NOT NULL UNIQUE,
                    pattern TEXT NOT NULL,
                    interval_value INTEGER NOT NULL DEFAULT 1,
                    day_of_week INTEGER,
                    end_date TEXT,
                    next_run_at TEXT,
                    last_generated_at TEXT,
                    FOREIGN KEY(event_id) REFERENCES events(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS user_stats (
                    id TEXT PRIMARY KEY,
                    guild_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    user_name TEXT NOT NULL,
                    attended INTEGER NOT NULL DEFAULT 0,
                    maybe INTEGER NOT NULL DEFAULT 0,
                    declined INTEGER NOT NULL DEFAULT 0,
                    no_show INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    UNIQUE(guild_id, user_id),
                    FOREIGN KEY(guild_id) REFERENCES guilds(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_events_guild_status_date ON events(guild_id, status, event_date);
                CREATE INDEX IF NOT EXISTS idx_reminders_due ON reminders(sent, scheduled_at);
                CREATE INDEX IF NOT EXISTS idx_participants_event_waitlist ON participants(event_id, is_waitlisted, waitlist_pos);

                """
            )
            template_columns = {
                row["name"]
                for row in self._connection.execute("PRAGMA table_info(templates)").fetchall()
            }
            guild_columns = {
                row["name"]
                for row in self._connection.execute("PRAGMA table_info(guilds)").fetchall()
            }
            if "creator_user_ids" not in guild_columns:
                self._connection.execute(
                    "ALTER TABLE guilds ADD COLUMN creator_user_ids TEXT NOT NULL DEFAULT ''"
                )
            if "creator_access_announcement_channel_id" not in guild_columns:
                self._connection.execute(
                    "ALTER TABLE guilds ADD COLUMN creator_access_announcement_channel_id TEXT"
                )
            if "display_style" not in template_columns:
                self._connection.execute(
                    "ALTER TABLE templates ADD COLUMN display_style TEXT NOT NULL DEFAULT 'buttons'"
                )
            if "is_hidden" not in template_columns:
                self._connection.execute(
                    "ALTER TABLE templates ADD COLUMN is_hidden INTEGER NOT NULL DEFAULT 0"
                )
            if "created_by_id" not in template_columns:
                self._connection.execute(
                    "ALTER TABLE templates ADD COLUMN created_by_id TEXT"
                )
            if "created_by_name" not in template_columns:
                self._connection.execute(
                    "ALTER TABLE templates ADD COLUMN created_by_name TEXT"
                )
            if "accent_colour" not in template_columns:
                self._connection.execute(
                    "ALTER TABLE templates ADD COLUMN accent_colour INTEGER"
                )
            if "is_prefab" not in template_columns:
                self._connection.execute(
                    "ALTER TABLE templates ADD COLUMN is_prefab INTEGER NOT NULL DEFAULT 0"
                )
            if "event_host_role_ids" not in guild_columns:
                self._connection.execute(
                    "ALTER TABLE guilds ADD COLUMN event_host_role_ids TEXT NOT NULL DEFAULT ''"
                )
                has_old = "event_manager_role_ids" in guild_columns
                if has_old:
                    self._connection.execute(
                        "UPDATE guilds SET event_host_role_ids = event_manager_role_ids WHERE event_host_role_ids = ''"
                    )
            if "event_host_user_ids" not in guild_columns:
                self._connection.execute(
                    "ALTER TABLE guilds ADD COLUMN event_host_user_ids TEXT NOT NULL DEFAULT ''"
                )
                has_old = "event_manager_user_ids" in guild_columns
                if has_old:
                    self._connection.execute(
                        "UPDATE guilds SET event_host_user_ids = event_manager_user_ids WHERE event_host_user_ids = ''"
                    )
            if "event_manager_role_ids" not in guild_columns:
                self._connection.execute(
                    "ALTER TABLE guilds ADD COLUMN event_manager_role_ids TEXT NOT NULL DEFAULT ''"
                )
            if "event_manager_user_ids" not in guild_columns:
                self._connection.execute(
                    "ALTER TABLE guilds ADD COLUMN event_manager_user_ids TEXT NOT NULL DEFAULT ''"
                )
            if "event_administrator_role_ids" not in guild_columns:
                self._connection.execute(
                    "ALTER TABLE guilds ADD COLUMN event_administrator_role_ids TEXT NOT NULL DEFAULT ''"
                )
            if "event_administrator_user_ids" not in guild_columns:
                self._connection.execute(
                    "ALTER TABLE guilds ADD COLUMN event_administrator_user_ids TEXT NOT NULL DEFAULT ''"
                )
            if "personnel_assistant_role_ids" not in guild_columns:
                self._connection.execute(
                    "ALTER TABLE guilds ADD COLUMN personnel_assistant_role_ids TEXT NOT NULL DEFAULT ''"
                )
            if "personnel_assistant_user_ids" not in guild_columns:
                self._connection.execute(
                    "ALTER TABLE guilds ADD COLUMN personnel_assistant_user_ids TEXT NOT NULL DEFAULT ''"
                )

            guild_rows = self._connection.execute("SELECT id FROM guilds").fetchall()
            for guild_row in guild_rows:
                await self._seed_default_templates_locked(str(guild_row["id"]))
            self._connection.commit()

    async def close(self) -> None:
        async with self._lock:
            self._connection.close()

    async def ensure_guild(self, guild_id: str, guild_name: str | None) -> dict[str, Any]:
        async with self._lock:
            row = self._connection.execute("SELECT * FROM guilds WHERE id = ?", (guild_id,)).fetchone()
            now = to_iso(utc_now())
            if row is None:
                self._connection.execute(
                    """
                    INSERT INTO guilds (
                        id, name, locale, timezone, default_reminders,
                        summary_channel_id, stats_channel_id, creator_access_announcement_channel_id, allowed_channel_ids,
                        creator_role_ids, creator_user_ids, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, NULL, NULL, NULL, '', '', '', ?, ?)
                    """,
                    (
                        guild_id,
                        guild_name,
                        SETTINGS.default_locale,
                        SETTINGS.default_timezone,
                        int_list_to_csv(DEFAULT_REMINDERS),
                        now,
                        now,
                    ),
                )
                self._connection.commit()
                await self._seed_default_templates_locked(guild_id)
                row = self._connection.execute("SELECT * FROM guilds WHERE id = ?", (guild_id,)).fetchone()
            elif guild_name and row["name"] != guild_name:
                self._connection.execute(
                    "UPDATE guilds SET name = ?, updated_at = ? WHERE id = ?",
                    (guild_name, now, guild_id),
                )
                self._connection.commit()
                row = self._connection.execute("SELECT * FROM guilds WHERE id = ?", (guild_id,)).fetchone()
            return self._guild_from_row(row)

    async def update_guild_setting(self, guild_id: str, field_name: str, value: str | None) -> None:
        allowed = {
            "timezone",
            "summary_channel_id",
            "stats_channel_id",
            "creator_access_announcement_channel_id",
            "allowed_channel_ids",
            "creator_role_ids",
            "creator_user_ids",
            "event_manager_role_ids",
            "event_manager_user_ids",
            "event_host_role_ids",
            "event_host_user_ids",
            "event_administrator_role_ids",
            "event_administrator_user_ids",
            "personnel_assistant_role_ids",
            "personnel_assistant_user_ids",
            "default_reminders",
        }
        if field_name not in allowed:
            raise ValueError(f"Unsupported guild setting: {field_name}")
        async with self._lock:
            self._connection.execute(
                f"UPDATE guilds SET {field_name} = ?, updated_at = ? WHERE id = ?",
                (value, to_iso(utc_now()), guild_id),
            )
            self._connection.commit()

    async def get_guild(self, guild_id: str) -> dict[str, Any] | None:
        async with self._lock:
            row = self._connection.execute("SELECT * FROM guilds WHERE id = ?", (guild_id,)).fetchone()
            return self._guild_from_row(row) if row else None

    async def get_template(self, guild_id: str, name: str | None = None, template_id: str | None = None) -> dict[str, Any] | None:
        async with self._lock:
            if template_id:
                row = self._connection.execute(
                    "SELECT * FROM templates WHERE guild_id = ? AND id = ?",
                    (guild_id, template_id),
                ).fetchone()
            elif name:
                row = self._connection.execute(
                    "SELECT * FROM templates WHERE guild_id = ? AND lower(name) = lower(?)",
                    (guild_id, name),
                ).fetchone()
            else:
                row = self._connection.execute(
                    "SELECT * FROM templates WHERE guild_id = ? AND is_default = 1 ORDER BY name LIMIT 1",
                    (guild_id,),
                ).fetchone()
            if row is None:
                return None
            options = self._connection.execute(
                "SELECT * FROM template_options WHERE template_id = ? ORDER BY sort_order ASC",
                (row["id"],),
            ).fetchall()
            return self._template_from_row(row, options)

    async def list_templates(self, guild_id: str) -> list[dict[str, Any]]:
        async with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM templates WHERE guild_id = ? AND is_hidden = 0 ORDER BY is_default DESC, lower(name) ASC",
                (guild_id,),
            ).fetchall()
            templates: list[dict[str, Any]] = []
            for row in rows:
                option_rows = self._connection.execute(
                    "SELECT * FROM template_options WHERE template_id = ? ORDER BY sort_order ASC",
                    (row["id"],),
                ).fetchall()
                templates.append(self._template_from_row(row, option_rows))
            return templates

    async def save_user_template(
        self,
        guild_id: str,
        *,
        name: str,
        display_style: str,
        accent_colour: int | None = None,
        options: list[dict[str, Any]],
        created_by_id: str,
        created_by_name: str,
        is_prefab: bool = False,
    ) -> dict[str, Any]:
        """Save a visible, user-created (or prefab) template.  Raises ValueError if the name is taken."""
        async with self._lock:
            existing = self._connection.execute(
                "SELECT id, created_by_id FROM templates WHERE guild_id = ? AND lower(name) = lower(?)",
                (guild_id, name),
            ).fetchone()
            if existing:
                if existing["created_by_id"] is None:
                    raise ValueError(f"Template `{name}` is a default template and cannot be replaced.")
                raise ValueError(f"A template named `{name}` already exists. Choose a different name.")

            template_id = uuid4().hex
            now = to_iso(utc_now())
            self._connection.execute(
                """
                INSERT INTO templates (
                    id, guild_id, name, display_style, accent_colour, is_default, is_prefab, is_hidden,
                    created_by_id, created_by_name, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 0, ?, 0, ?, ?, ?, ?)
                """,
                (template_id, guild_id, name, display_style, accent_colour, int(is_prefab), created_by_id, created_by_name, now, now),
            )
            for index, option in enumerate(options):
                self._connection.execute(
                    """
                    INSERT INTO template_options (id, template_id, emoji, label, max_slots, sort_order, category)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        uuid4().hex,
                        template_id,
                        option["emoji"],
                        option["label"],
                        option.get("max_slots"),
                        index,
                        option.get("category", "signup"),
                    ),
                )
            self._connection.commit()
            row = self._connection.execute("SELECT * FROM templates WHERE id = ?", (template_id,)).fetchone()
            option_rows = self._connection.execute(
                "SELECT * FROM template_options WHERE template_id = ? ORDER BY sort_order ASC",
                (template_id,),
            ).fetchall()
            return self._template_from_row(row, option_rows)

    async def overwrite_user_template(
        self,
        guild_id: str,
        *,
        name: str,
        display_style: str,
        accent_colour: int | None = None,
        options: list[dict[str, Any]],
        updated_by_id: str,
        updated_by_name: str,
    ) -> dict[str, Any]:
        """Replace the options/style of an existing user-created template.  Raises ValueError if not found or is default."""
        async with self._lock:
            row = self._connection.execute(
                "SELECT id, created_by_id FROM templates WHERE guild_id = ? AND lower(name) = lower(?)",
                (guild_id, name),
            ).fetchone()
            if row is None:
                raise ValueError(f"Template `{name}` was not found.")
            if row["created_by_id"] is None:
                raise ValueError(f"Template `{name}` is a built-in default template and cannot be overwritten.")
            template_id = row["id"]
            now = to_iso(utc_now())
            self._connection.execute(
                "UPDATE templates SET display_style = ?, accent_colour = ?, updated_at = ?, created_by_id = ?, created_by_name = ? WHERE id = ?",
                (display_style, accent_colour, now, updated_by_id, updated_by_name, template_id),
            )
            self._connection.execute("DELETE FROM template_options WHERE template_id = ?", (template_id,))
            for index, option in enumerate(options):
                self._connection.execute(
                    """
                    INSERT INTO template_options (id, template_id, emoji, label, max_slots, sort_order, category)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        uuid4().hex,
                        template_id,
                        option["emoji"],
                        option["label"],
                        option.get("max_slots"),
                        index,
                        option.get("category", "signup"),
                    ),
                )
            self._connection.commit()
            updated_row = self._connection.execute("SELECT * FROM templates WHERE id = ?", (template_id,)).fetchone()
            option_rows = self._connection.execute(
                "SELECT * FROM template_options WHERE template_id = ? ORDER BY sort_order ASC",
                (template_id,),
            ).fetchall()
            return self._template_from_row(updated_row, option_rows)

    async def list_templates_by_owner(self, guild_id: str, owner_id: str) -> list[dict[str, Any]]:
        """List templates created by a specific user in a guild (non-hidden only)."""
        async with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM templates WHERE guild_id = ? AND created_by_id = ? AND is_hidden = 0 ORDER BY is_prefab DESC, name ASC",
                (guild_id, owner_id),
            ).fetchall()
            templates: list[dict[str, Any]] = []
            for row in rows:
                option_rows = self._connection.execute(
                    "SELECT * FROM template_options WHERE template_id = ? ORDER BY sort_order ASC",
                    (row["id"],),
                ).fetchall()
                templates.append(self._template_from_row(row, option_rows))
            return templates

    async def create_share_code(
        self,
        guild_id: str,
        creator_id: str,
        template: dict[str, Any],
    ) -> str:
        """Generate a cryptographically random single-use share code for a template.

        The stored payload contains only non-sensitive structural data — no internal IDs,
        guild IDs, or user IDs are embedded in the code or its payload.
        Returns the share code string.
        """
        safe_data = json.dumps({
            "display_style": template.get("display_style", "buttons"),
            "accent_colour": template.get("accent_colour"),
            "options": [
                {
                    "emoji": opt["emoji"],
                    "label": opt["label"],
                    "max_slots": opt.get("max_slots"),
                    "category": opt.get("category", "signup"),
                }
                for opt in cast(list[dict[str, Any]], template.get("options") or [])
            ],
        })
        now = utc_now()
        expires_at = now + timedelta(hours=24)
        async with self._lock:
            # Generate a unique code (collision is astronomically unlikely but guard anyway)
            code = secrets.token_urlsafe(32)
            while self._connection.execute(
                "SELECT 1 FROM template_share_codes WHERE code = ?", (code,)
            ).fetchone():
                code = secrets.token_urlsafe(32)
            self._connection.execute(
                """
                INSERT INTO template_share_codes
                    (code, guild_id, creator_id, template_data, created_at, expires_at, used)
                VALUES (?, ?, ?, ?, ?, ?, 0)
                """,
                (code, guild_id, creator_id, safe_data, to_iso(now), to_iso(expires_at)),
            )
            self._connection.commit()
        return code

    async def redeem_share_code(
        self,
        code: str,
        *,
        guild_id: str,
        new_name: str,
        created_by_id: str,
        created_by_name: str,
    ) -> dict[str, Any]:
        """Validate and redeem a share code, creating a new independent template.

        Raises ValueError on invalid, expired, or already-used codes.
        The entire validate→mark-used→create sequence is atomic under the lock
        to prevent race conditions / replay attacks.
        """
        async with self._lock:
            row = self._connection.execute(
                "SELECT * FROM template_share_codes WHERE code = ?",
                (code.strip(),),
            ).fetchone()
            if row is None:
                raise ValueError("Share code not found. Check that you entered it correctly.")
            if row["used"]:
                raise ValueError("This share code has already been used and is no longer valid.")
            now = utc_now()
            expires_at = from_iso(row["expires_at"])
            if expires_at is not None and expires_at < now:
                raise ValueError("This share code has expired (valid for 24 hours).")
            # Check for name collision
            collision = self._connection.execute(
                "SELECT id FROM templates WHERE guild_id = ? AND lower(name) = lower(?)",
                (guild_id, new_name),
            ).fetchone()
            if collision:
                raise ValueError(f"A template named `{new_name}` already exists in this server. Choose a different name.")
            # Mark the code as used atomically (prevents replay attacks)
            self._connection.execute(
                "UPDATE template_share_codes SET used = 1, used_by_id = ?, used_at = ? WHERE code = ?",
                (created_by_id, to_iso(now), code),
            )
            # Create the new template from the stored safe payload
            template_data = json.loads(row["template_data"])
            display_style = str(template_data.get("display_style", "buttons"))
            if display_style not in ("buttons", "menu", "v2"):
                display_style = "buttons"
            accent_colour = template_data.get("accent_colour")
            options: list[dict[str, Any]] = template_data.get("options") or []
            template_id = uuid4().hex
            self._connection.execute(
                """
                INSERT INTO templates (
                    id, guild_id, name, display_style, accent_colour, is_default, is_prefab, is_hidden,
                    created_by_id, created_by_name, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 0, 0, 0, ?, ?, ?, ?)
                """,
                (template_id, guild_id, new_name, display_style, accent_colour,
                 created_by_id, created_by_name, to_iso(now), to_iso(now)),
            )
            for index, option in enumerate(options):
                self._connection.execute(
                    """
                    INSERT INTO template_options (id, template_id, emoji, label, max_slots, sort_order, category)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        uuid4().hex,
                        template_id,
                        option["emoji"],
                        option["label"],
                        option.get("max_slots"),
                        index,
                        option.get("category", "signup"),
                    ),
                )
            self._connection.commit()
            new_row = self._connection.execute("SELECT * FROM templates WHERE id = ?", (template_id,)).fetchone()
            option_rows = self._connection.execute(
                "SELECT * FROM template_options WHERE template_id = ? ORDER BY sort_order ASC",
                (template_id,),
            ).fetchall()
            return self._template_from_row(new_row, option_rows)

    async def delete_template(self, guild_id: str, template_id: str) -> bool:
        """Delete a template by ID.  Returns True if deleted, False if not found."""
        async with self._lock:
            row = self._connection.execute(
                "SELECT id FROM templates WHERE guild_id = ? AND id = ?",
                (guild_id, template_id),
            ).fetchone()
            if row is None:
                return False
            self._connection.execute("DELETE FROM templates WHERE id = ?", (template_id,))
            self._connection.commit()
            return True

    async def create_hidden_template_variant(
        self,
        guild_id: str,
        *,
        base_name: str,
        display_style: str,
        options: list[dict[str, Any]],
    ) -> dict[str, Any]:
        async with self._lock:
            template_id = uuid4().hex
            now = to_iso(utc_now())
            hidden_name = f"_draft_{base_name}_{template_id[:8]}"
            self._connection.execute(
                "INSERT INTO templates (id, guild_id, name, display_style, is_default, is_hidden, created_at, updated_at) VALUES (?, ?, ?, ?, 0, 1, ?, ?)",
                (
                    template_id,
                    guild_id,
                    hidden_name,
                    display_style,
                    now,
                    now,
                ),
            )
            for index, option in enumerate(options):
                self._connection.execute(
                    """
                    INSERT INTO template_options (id, template_id, emoji, label, max_slots, sort_order, category)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        uuid4().hex,
                        template_id,
                        option["emoji"],
                        option["label"],
                        option["max_slots"],
                        index,
                        option["category"],
                    ),
                )
            self._connection.commit()
            row = self._connection.execute("SELECT * FROM templates WHERE id = ?", (template_id,)).fetchone()
            option_rows = self._connection.execute(
                "SELECT * FROM template_options WHERE template_id = ? ORDER BY sort_order ASC",
                (template_id,),
            ).fetchall()
            return self._template_from_row(row, option_rows)

    async def create_event(
        self,
        *,
        guild_id: str,
        channel_id: str,
        creator_id: str,
        title: str,
        description: str | None,
        image_url: str | None,
        event_date: datetime,
        duration: int | None,
        max_participants: int | None,
        ping_role_id: str | None,
        allowed_role_id: str | None,
        close_at: datetime | None,
        template_id: str,
        reminders: list[int],
        recurrence: dict[str, Any] | None,
    ) -> dict[str, Any]:
        async with self._lock:
            event_id = uuid4().hex
            now = to_iso(utc_now())
            self._connection.execute(
                """
                INSERT INTO events (
                    id, guild_id, template_id, channel_id, message_id, creator_id, title,
                    description, image_url, event_date, duration, max_participants,
                    ping_role_id, allowed_role_id, close_at, status, summary_sent,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    event_id,
                    guild_id,
                    template_id,
                    channel_id,
                    creator_id,
                    title,
                    description,
                    image_url,
                    to_iso(event_date),
                    duration,
                    max_participants,
                    ping_role_id,
                    allowed_role_id,
                    to_iso(close_at),
                    STATUS_OPEN,
                    now,
                    now,
                ),
            )
            for minutes_before in reminders:
                scheduled_at = event_date - timedelta(minutes=minutes_before)
                if scheduled_at > utc_now():
                    self._connection.execute(
                        "INSERT INTO reminders (id, event_id, minutes_before, scheduled_at, sent) VALUES (?, ?, ?, ?, 0)",
                        (uuid4().hex, event_id, minutes_before, to_iso(scheduled_at)),
                    )
            if recurrence:
                self._connection.execute(
                    """
                    INSERT INTO recurrences (
                        id, event_id, pattern, interval_value, day_of_week, end_date, next_run_at, last_generated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
                    """,
                    (
                        uuid4().hex,
                        event_id,
                        recurrence["pattern"],
                        recurrence.get("interval", 1),
                        recurrence.get("day_of_week"),
                        to_iso(recurrence.get("end_date")),
                        to_iso(event_date),
                    ),
                )
            self._connection.commit()
            return self._event_from_id_locked(event_id)

    async def set_event_message_id(self, event_id: str, message_id: str) -> None:
        async with self._lock:
            self._connection.execute(
                "UPDATE events SET message_id = ?, updated_at = ? WHERE id = ?",
                (message_id, to_iso(utc_now()), event_id),
            )
            self._connection.commit()

    async def get_event(self, event_id: str) -> dict[str, Any] | None:
        async with self._lock:
            row = self._connection.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
            if row is None:
                return None
            return self._event_from_row_locked(row)

    async def get_event_by_identifier(self, guild_id: str, identifier: str) -> dict[str, Any] | None:
        normalized = identifier.strip().lower()
        if not normalized:
            return None
        async with self._lock:
            exact_row = self._connection.execute(
                "SELECT * FROM events WHERE guild_id = ? AND lower(id) = ?",
                (guild_id, normalized),
            ).fetchone()
            if exact_row is not None:
                return self._event_from_row_locked(exact_row)

            prefix_rows = self._connection.execute(
                "SELECT * FROM events WHERE guild_id = ? AND lower(id) LIKE ? ORDER BY event_date ASC LIMIT 2",
                (guild_id, f"{normalized}%"),
            ).fetchall()
            if len(prefix_rows) == 1:
                return self._event_from_row_locked(prefix_rows[0])
            if len(prefix_rows) > 1:
                raise ValueError("Multiple events match that ID prefix. Provide more characters.")
            return None

    async def delete_event(self, event_id: str) -> None:
        async with self._lock:
            self._connection.execute("DELETE FROM events WHERE id = ?", (event_id,))
            self._connection.commit()

    async def list_recent_events_for_lookup(
        self,
        guild_id: str,
        *,
        query: str | None = None,
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        normalized = (query or "").strip().lower()
        async with self._lock:
            sql = "SELECT * FROM events WHERE guild_id = ?"
            params: list[Any] = [guild_id]
            if normalized:
                sql += " AND (lower(id) LIKE ? OR lower(title) LIKE ?)"
                params.extend([f"{normalized}%", f"%{normalized}%"])
            sql += " ORDER BY CASE WHEN status IN (?, ?) THEN 0 ELSE 1 END, updated_at DESC LIMIT ?"
            params.extend([STATUS_OPEN, STATUS_CLOSED, limit])
            rows = self._connection.execute(sql, tuple(params)).fetchall()
            return [self._event_from_row_locked(row) for row in rows]

    async def list_events(
        self,
        guild_id: str,
        *,
        statuses: list[str] | None = None,
        from_date: datetime | None = None,
        creator_id: str | None = None,
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        async with self._lock:
            query = "SELECT * FROM events WHERE guild_id = ?"
            params: list[Any] = [guild_id]
            if statuses:
                placeholders = ",".join("?" for _ in statuses)
                query += f" AND status IN ({placeholders})"
                params.extend(statuses)
            if from_date:
                query += " AND event_date >= ?"
                params.append(to_iso(from_date))
            if creator_id:
                query += " AND creator_id = ?"
                params.append(creator_id)
            query += " ORDER BY event_date ASC LIMIT ?"
            params.append(limit)
            rows = self._connection.execute(query, tuple(params)).fetchall()
            return [self._event_from_row_locked(row) for row in rows]

    async def list_events_with_messages(self) -> list[dict[str, Any]]:
        async with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM events WHERE message_id IS NOT NULL AND status IN (?, ?)",
                (STATUS_OPEN, STATUS_CLOSED),
            ).fetchall()
            return [self._event_from_row_locked(row) for row in rows]

    async def list_recent_concluded_events(
        self,
        guild_id: str,
        *,
        limit: int = bot_constants.MAX_CONCLUDED_EVENTS,
    ) -> list[dict[str, Any]]:
        async with self._lock:
            rows = self._connection.execute(
                """
                SELECT * FROM events
                WHERE guild_id = ? AND status IN (?, ?)
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (guild_id, STATUS_COMPLETED, STATUS_CANCELLED, limit),
            ).fetchall()
            return [self._event_from_row_locked(row) for row in rows]

    async def register_participant(self, event_id: str, user_id: str, user_name: str, emoji: str) -> RegistrationResult:
        async with self._lock:
            event = self._event_from_id_locked(event_id)
            if event["status"] not in {STATUS_OPEN}:
                raise ValueError("Registrations are closed for this event.")

            option = next((item for item in event["template"]["options"] if item["emoji"] == emoji), None)
            if option is None:
                raise ValueError("Unknown signup option.")

            existing = self._connection.execute(
                "SELECT * FROM participants WHERE event_id = ? AND user_id = ?",
                (event_id, user_id),
            ).fetchone()
            if existing and existing["option_emoji"] == emoji:
                return self._withdraw_locked(event_id, user_id)

            current_for_option = sum(
                1
                for participant in event["participants"]
                if participant["option_emoji"] == emoji and not participant["is_waitlisted"]
            )
            option_limit = option["max_slots"]
            total_active = sum(1 for participant in event["participants"] if not participant["is_waitlisted"])
            should_waitlist = False
            if option_limit is not None and current_for_option >= option_limit:
                should_waitlist = True
            if event["max_participants"] is not None and total_active >= event["max_participants"]:
                should_waitlist = True

            promoted_user_id: str | None = None
            now = to_iso(utc_now())
            if existing:
                old_emoji = existing["option_emoji"]
                waitlist_pos = self._get_max_waitlist_pos_locked(event_id) + 1 if should_waitlist else None
                self._connection.execute(
                    """
                    UPDATE participants
                    SET user_name = ?, option_emoji = ?, option_label = ?, is_waitlisted = ?, waitlist_pos = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        user_name,
                        emoji,
                        option["label"],
                        1 if should_waitlist else 0,
                        waitlist_pos,
                        now,
                        existing["id"],
                    ),
                )
                promoted_user_id = self._promote_from_waitlist_locked(event_id, old_emoji)
                self._connection.commit()
                return RegistrationResult(
                    action="waitlisted" if should_waitlist else "changed",
                    waitlist_pos=waitlist_pos,
                    promoted_user_id=promoted_user_id,
                )

            waitlist_pos = self._get_max_waitlist_pos_locked(event_id) + 1 if should_waitlist else None
            self._connection.execute(
                """
                INSERT INTO participants (
                    id, event_id, user_id, user_name, option_emoji, option_label,
                    is_waitlisted, waitlist_pos, joined_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    uuid4().hex,
                    event_id,
                    user_id,
                    user_name,
                    emoji,
                    option["label"],
                    1 if should_waitlist else 0,
                    waitlist_pos,
                    now,
                    now,
                ),
            )
            self._connection.commit()
            return RegistrationResult(action="waitlisted" if should_waitlist else "joined", waitlist_pos=waitlist_pos)

    async def withdraw_participant(self, event_id: str, user_id: str) -> RegistrationResult:
        async with self._lock:
            result = self._withdraw_locked(event_id, user_id)
            self._connection.commit()
            return result

    async def get_due_reminders(self) -> list[dict[str, Any]]:
        async with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM reminders WHERE sent = 0 AND scheduled_at <= ? ORDER BY scheduled_at ASC",
                (to_iso(utc_now()),),
            ).fetchall()
            results: list[dict[str, Any]] = []
            for row in rows:
                event = self._event_from_id_locked(row["event_id"])
                if event["status"] in {STATUS_CANCELLED, STATUS_COMPLETED}:
                    continue
                results.append(
                    {
                        "id": row["id"],
                        "event_id": row["event_id"],
                        "minutes_before": row["minutes_before"],
                        "scheduled_at": from_iso(row["scheduled_at"]),
                        "event": event,
                    }
                )
            return results

    async def mark_reminder_sent(self, reminder_id: str) -> None:
        async with self._lock:
            self._connection.execute("UPDATE reminders SET sent = 1 WHERE id = ?", (reminder_id,))
            self._connection.commit()

    async def get_due_closures(self) -> list[dict[str, Any]]:
        async with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM events WHERE status = ? AND close_at IS NOT NULL AND close_at <= ?",
                (STATUS_OPEN, to_iso(utc_now())),
            ).fetchall()
            return [self._event_from_row_locked(row) for row in rows]

    async def close_event(self, event_id: str) -> None:
        await self._set_event_status(event_id, STATUS_CLOSED)

    async def cancel_event(self, event_id: str) -> list[dict[str, Any]]:
        async with self._lock:
            event = self._event_from_id_locked(event_id)
            self._connection.execute(
                "UPDATE events SET status = ?, updated_at = ? WHERE id = ?",
                (STATUS_CANCELLED, to_iso(utc_now()), event_id),
            )
            pruned_events = self._prune_excess_concluded_events_locked(event["guild_id"])
            self._connection.commit()
            return pruned_events

    async def get_due_summaries(self) -> list[dict[str, Any]]:
        async with self._lock:
            cutoff = utc_now() - timedelta(minutes=SETTINGS.summary_delay_minutes)
            rows = self._connection.execute(
                "SELECT * FROM events WHERE summary_sent = 0 AND status IN (?, ?) AND event_date <= ?",
                (STATUS_OPEN, STATUS_CLOSED, to_iso(cutoff)),
            ).fetchall()
            return [self._event_from_row_locked(row) for row in rows]

    async def mark_summary_sent(self, event_id: str) -> list[dict[str, Any]]:
        async with self._lock:
            event = self._event_from_id_locked(event_id)
            self._increment_stats_locked(event)
            self._connection.execute(
                "UPDATE events SET summary_sent = 1, status = ?, updated_at = ? WHERE id = ?",
                (STATUS_COMPLETED, to_iso(utc_now()), event_id),
            )
            pruned_events = self._prune_excess_concluded_events_locked(event["guild_id"])
            self._connection.commit()
            return pruned_events

    async def get_due_recurrences(self) -> list[dict[str, Any]]:
        async with self._lock:
            rows = self._connection.execute(
                """
                SELECT * FROM recurrences
                WHERE next_run_at IS NOT NULL
                  AND next_run_at <= ?
                  AND (last_generated_at IS NULL OR last_generated_at < next_run_at)
                """,
                (to_iso(utc_now()),),
            ).fetchall()
            results: list[dict[str, Any]] = []
            for row in rows:
                event = self._event_from_id_locked(row["event_id"])
                results.append(
                    {
                        "id": row["id"],
                        "pattern": row["pattern"],
                        "interval": row["interval_value"],
                        "day_of_week": row["day_of_week"],
                        "end_date": from_iso(row["end_date"]),
                        "next_run_at": from_iso(row["next_run_at"]),
                        "event": event,
                    }
                )
            return results

    async def generate_next_occurrence(self, recurrence_id: str) -> dict[str, Any] | None:
        async with self._lock:
            recurrence = self._connection.execute("SELECT * FROM recurrences WHERE id = ?", (recurrence_id,)).fetchone()
            if recurrence is None:
                return None
            event = self._event_from_id_locked(recurrence["event_id"])
            current_date = event["event_date"]
            next_date = self._calculate_next_occurrence(current_date, recurrence["pattern"], recurrence["interval_value"])
            end_date = from_iso(recurrence["end_date"])
            if end_date and next_date > end_date:
                self._connection.execute(
                    "UPDATE recurrences SET last_generated_at = ? WHERE id = ?",
                    (to_iso(utc_now()), recurrence_id),
                )
                self._connection.commit()
                return None

            new_event_id = uuid4().hex
            now = to_iso(utc_now())
            new_close_at = None
            if event["close_at"] is not None:
                delta = event["event_date"] - event["close_at"]
                new_close_at = next_date - delta
            self._connection.execute(
                """
                INSERT INTO events (
                    id, guild_id, template_id, channel_id, message_id, creator_id, title,
                    description, image_url, event_date, duration, max_participants,
                    ping_role_id, allowed_role_id, close_at, status, summary_sent,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    new_event_id,
                    event["guild_id"],
                    event["template_id"],
                    event["channel_id"],
                    event["creator_id"],
                    event["title"],
                    event["description"],
                    event["image_url"],
                    to_iso(next_date),
                    event["duration"],
                    event["max_participants"],
                    event["ping_role_id"],
                    event["allowed_role_id"],
                    to_iso(new_close_at),
                    STATUS_OPEN,
                    now,
                    now,
                ),
            )
            reminders = self._connection.execute(
                "SELECT * FROM reminders WHERE event_id = ? ORDER BY minutes_before ASC",
                (event["id"],),
            ).fetchall()
            for reminder in reminders:
                scheduled_at = next_date - timedelta(minutes=reminder["minutes_before"])
                if scheduled_at > utc_now():
                    self._connection.execute(
                        "INSERT INTO reminders (id, event_id, minutes_before, scheduled_at, sent) VALUES (?, ?, ?, ?, 0)",
                        (uuid4().hex, new_event_id, reminder["minutes_before"], to_iso(scheduled_at)),
                    )
            self._connection.execute(
                """
                INSERT INTO recurrences (
                    id, event_id, pattern, interval_value, day_of_week, end_date, next_run_at, last_generated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    uuid4().hex,
                    new_event_id,
                    recurrence["pattern"],
                    recurrence["interval_value"],
                    recurrence["day_of_week"],
                    recurrence["end_date"],
                    to_iso(next_date),
                ),
            )
            self._connection.execute(
                "UPDATE recurrences SET last_generated_at = ? WHERE id = ?",
                (to_iso(utc_now()), recurrence_id),
            )
            self._connection.commit()
            return self._event_from_id_locked(new_event_id)

    async def cleanup_old_events(self) -> None:
        async with self._lock:
            cutoff = utc_now() - timedelta(days=SETTINGS.cleanup_days_after_event)
            self._connection.execute(
                "DELETE FROM events WHERE status IN (?, ?, ?) AND event_date < ?",
                (STATUS_COMPLETED, STATUS_CANCELLED, STATUS_CLOSED, to_iso(cutoff)),
            )
            self._connection.commit()

    async def get_all_stats(self, guild_id: str) -> list[dict[str, Any]]:
        async with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM user_stats WHERE guild_id = ? ORDER BY attended DESC, maybe DESC, declined ASC, user_name ASC",
                (guild_id,),
            ).fetchall()
            return [dict(row) for row in rows]

    async def get_top_stats(self, guild_id: str, limit: int = 10) -> list[dict[str, Any]]:
        async with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM user_stats WHERE guild_id = ? ORDER BY attended DESC, maybe DESC, declined ASC, user_name ASC LIMIT ?",
                (guild_id, limit),
            ).fetchall()
            return [dict(row) for row in rows]

    def _guild_from_row(self, row: sqlite3.Row) -> dict[str, Any]:
        row_keys = row.keys()
        return {
            "id": row["id"],
            "name": row["name"],
            "locale": row["locale"],
            "timezone": row["timezone"],
            "default_reminders": parse_int_list(row["default_reminders"]),
            "summary_channel_id": row["summary_channel_id"],
            "stats_channel_id": row["stats_channel_id"],
            "creator_access_announcement_channel_id": row["creator_access_announcement_channel_id"],
            "allowed_channel_ids": csv_to_list(row["allowed_channel_ids"]),
            "creator_role_ids": csv_to_list(row["creator_role_ids"]),
            "creator_user_ids": csv_to_list(row["creator_user_ids"]),
            "event_manager_role_ids": csv_to_list(row["event_manager_role_ids"]) if "event_manager_role_ids" in row_keys else [],
            "event_manager_user_ids": csv_to_list(row["event_manager_user_ids"]) if "event_manager_user_ids" in row_keys else [],
            "event_host_role_ids": csv_to_list(row["event_host_role_ids"]) if "event_host_role_ids" in row_keys else [],
            "event_host_user_ids": csv_to_list(row["event_host_user_ids"]) if "event_host_user_ids" in row_keys else [],
            "event_administrator_role_ids": csv_to_list(row["event_administrator_role_ids"]) if "event_administrator_role_ids" in row_keys else [],
            "event_administrator_user_ids": csv_to_list(row["event_administrator_user_ids"]) if "event_administrator_user_ids" in row_keys else [],
            "personnel_assistant_role_ids": csv_to_list(row["personnel_assistant_role_ids"]) if "personnel_assistant_role_ids" in row_keys else [],
            "personnel_assistant_user_ids": csv_to_list(row["personnel_assistant_user_ids"]) if "personnel_assistant_user_ids" in row_keys else [],
        }

    async def _set_event_status(self, event_id: str, status: str) -> None:
        async with self._lock:
            self._connection.execute(
                "UPDATE events SET status = ?, updated_at = ? WHERE id = ?",
                (status, to_iso(utc_now()), event_id),
            )
            self._connection.commit()

    def _prune_excess_concluded_events_locked(self, guild_id: str, keep: int = bot_constants.MAX_CONCLUDED_EVENTS) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            """
            SELECT * FROM events
            WHERE guild_id = ? AND status IN (?, ?)
            ORDER BY updated_at DESC
            LIMIT -1 OFFSET ?
            """,
            (guild_id, STATUS_COMPLETED, STATUS_CANCELLED, keep),
        ).fetchall()
        pruned_events = [self._event_from_row_locked(row) for row in rows]
        for row in rows:
            self._connection.execute("DELETE FROM events WHERE id = ?", (row["id"],))
        return pruned_events

    async def _seed_default_templates_locked(self, guild_id: str) -> None:
        for template in DEFAULT_TEMPLATES:
            existing = self._connection.execute(
                "SELECT id FROM templates WHERE guild_id = ? AND name = ?",
                (guild_id, template["name"]),
            ).fetchone()
            if existing:
                self._connection.execute(
                    "UPDATE templates SET display_style = ?, updated_at = ? WHERE id = ?",
                    (
                        cast(str, template.get("display_style", "v2")),
                        to_iso(utc_now()),
                        existing["id"],
                    ),
                )
                continue
            template_id = uuid4().hex
            now = to_iso(utc_now())
            self._connection.execute(
                "INSERT INTO templates (id, guild_id, name, display_style, is_default, is_hidden, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 0, ?, ?)",
                (
                    template_id,
                    guild_id,
                    template["name"],
                    cast(str, template.get("display_style", "buttons")),
                    1 if template["is_default"] else 0,
                    now,
                    now,
                ),
            )
            template_options = cast(list[dict[str, Any]], template["options"])
            for index, option in enumerate(template_options):
                self._connection.execute(
                    """
                    INSERT INTO template_options (id, template_id, emoji, label, max_slots, sort_order, category)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        uuid4().hex,
                        template_id,
                        option["emoji"],
                        option["label"],
                        option["max_slots"],
                        index,
                        option["category"],
                    ),
                )
        self._connection.commit()

    def _template_from_row(self, row: sqlite3.Row, options: list[sqlite3.Row]) -> dict[str, Any]:
        row_keys = row.keys()
        return {
            "id": row["id"],
            "guild_id": row["guild_id"],
            "name": row["name"],
            "display_style": row["display_style"],
            "accent_colour": row["accent_colour"] if "accent_colour" in row_keys else None,
            "is_default": bool(row["is_default"]),
            "is_prefab": bool(row["is_prefab"]) if "is_prefab" in row_keys else False,
            "is_hidden": bool(row["is_hidden"]),
            "created_by_id": row["created_by_id"] if "created_by_id" in row_keys else None,
            "created_by_name": row["created_by_name"] if "created_by_name" in row_keys else None,
            "options": [
                {
                    "emoji": option["emoji"],
                    "label": option["label"],
                    "max_slots": option["max_slots"],
                    "sort_order": option["sort_order"],
                    "category": option["category"],
                }
                for option in options
            ],
        }

    def _event_from_id_locked(self, event_id: str) -> dict[str, Any]:
        row = self._connection.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
        if row is None:
            raise ValueError("Event not found.")
        return self._event_from_row_locked(row)

    def _event_from_row_locked(self, row: sqlite3.Row) -> dict[str, Any]:
        template = None
        if row["template_id"]:
            template_row = self._connection.execute("SELECT * FROM templates WHERE id = ?", (row["template_id"],)).fetchone()
            if template_row:
                option_rows = self._connection.execute(
                    "SELECT * FROM template_options WHERE template_id = ? ORDER BY sort_order ASC",
                    (row["template_id"],),
                ).fetchall()
                template = self._template_from_row(template_row, option_rows)
        participant_rows = self._connection.execute(
            "SELECT * FROM participants WHERE event_id = ? ORDER BY is_waitlisted ASC, joined_at ASC",
            (row["id"],),
        ).fetchall()
        reminder_rows = self._connection.execute(
            "SELECT * FROM reminders WHERE event_id = ? ORDER BY minutes_before ASC",
            (row["id"],),
        ).fetchall()
        recurrence_row = self._connection.execute(
            "SELECT * FROM recurrences WHERE event_id = ?",
            (row["id"],),
        ).fetchone()
        return {
            "id": row["id"],
            "guild_id": row["guild_id"],
            "template_id": row["template_id"],
            "channel_id": row["channel_id"],
            "message_id": row["message_id"],
            "creator_id": row["creator_id"],
            "title": row["title"],
            "description": row["description"],
            "image_url": row["image_url"],
            "event_date": from_iso(row["event_date"]),
            "duration": row["duration"],
            "max_participants": row["max_participants"],
            "ping_role_id": row["ping_role_id"],
            "allowed_role_id": row["allowed_role_id"],
            "close_at": from_iso(row["close_at"]),
            "status": row["status"],
            "summary_sent": bool(row["summary_sent"]),
            "template": template,
            "participants": [
                {
                    "id": participant["id"],
                    "user_id": participant["user_id"],
                    "user_name": participant["user_name"],
                    "option_emoji": participant["option_emoji"],
                    "option_label": participant["option_label"],
                    "is_waitlisted": bool(participant["is_waitlisted"]),
                    "waitlist_pos": participant["waitlist_pos"],
                }
                for participant in participant_rows
            ],
            "reminders": [
                {
                    "id": reminder["id"],
                    "minutes_before": reminder["minutes_before"],
                    "scheduled_at": from_iso(reminder["scheduled_at"]),
                    "sent": bool(reminder["sent"]),
                }
                for reminder in reminder_rows
            ],
            "recurrence": {
                "id": recurrence_row["id"],
                "pattern": recurrence_row["pattern"],
                "interval": recurrence_row["interval_value"],
                "day_of_week": recurrence_row["day_of_week"],
                "end_date": from_iso(recurrence_row["end_date"]),
                "next_run_at": from_iso(recurrence_row["next_run_at"]),
            }
            if recurrence_row
            else None,
        }

    def _get_max_waitlist_pos_locked(self, event_id: str) -> int:
        row = self._connection.execute(
            "SELECT MAX(waitlist_pos) AS max_pos FROM participants WHERE event_id = ? AND is_waitlisted = 1",
            (event_id,),
        ).fetchone()
        return int(row["max_pos"] or 0)

    def _withdraw_locked(self, event_id: str, user_id: str) -> RegistrationResult:
        participant = self._connection.execute(
            "SELECT * FROM participants WHERE event_id = ? AND user_id = ?",
            (event_id, user_id),
        ).fetchone()
        if participant is None:
            raise ValueError("User is not registered for this event.")
        self._connection.execute("DELETE FROM participants WHERE id = ?", (participant["id"],))
        promoted_user_id = None
        if not bool(participant["is_waitlisted"]):
            promoted_user_id = self._promote_from_waitlist_locked(event_id, participant["option_emoji"])
        else:
            self._reorder_waitlist_locked(event_id)
        return RegistrationResult(action="withdrawn", promoted_user_id=promoted_user_id)

    def _promote_from_waitlist_locked(self, event_id: str, option_emoji: str) -> str | None:
        event = self._event_from_id_locked(event_id)
        option = next((item for item in event["template"]["options"] if item["emoji"] == option_emoji), None)
        if option is None:
            return None
        total_active = sum(1 for participant in event["participants"] if not participant["is_waitlisted"])
        if event["max_participants"] is not None and total_active >= event["max_participants"]:
            return None
        active_for_option = sum(
            1
            for participant in event["participants"]
            if participant["option_emoji"] == option_emoji and not participant["is_waitlisted"]
        )
        if option["max_slots"] is not None and active_for_option >= option["max_slots"]:
            return None
        next_waitlisted = self._connection.execute(
            """
            SELECT * FROM participants
            WHERE event_id = ? AND option_emoji = ? AND is_waitlisted = 1
            ORDER BY waitlist_pos ASC, joined_at ASC
            LIMIT 1
            """,
            (event_id, option_emoji),
        ).fetchone()
        if next_waitlisted is None:
            return None
        self._connection.execute(
            "UPDATE participants SET is_waitlisted = 0, waitlist_pos = NULL, updated_at = ? WHERE id = ?",
            (to_iso(utc_now()), next_waitlisted["id"]),
        )
        self._reorder_waitlist_locked(event_id)
        return str(next_waitlisted["user_id"])

    def _reorder_waitlist_locked(self, event_id: str) -> None:
        rows = self._connection.execute(
            "SELECT id FROM participants WHERE event_id = ? AND is_waitlisted = 1 ORDER BY waitlist_pos ASC, joined_at ASC",
            (event_id,),
        ).fetchall()
        for index, row in enumerate(rows, start=1):
            self._connection.execute(
                "UPDATE participants SET waitlist_pos = ?, updated_at = ? WHERE id = ?",
                (index, to_iso(utc_now()), row["id"]),
            )

    def _increment_stats_locked(self, event: dict[str, Any]) -> None:
        now = to_iso(utc_now())
        template_options = cast(list[dict[str, Any]], event["template"]["options"] if event["template"] else [])
        option_categories: dict[str, str] = {
            option["emoji"]: option["category"]
            for option in template_options
        }
        for participant in event["participants"]:
            if participant["is_waitlisted"]:
                continue
            category = option_categories.get(participant["option_emoji"], "signup")
            row = self._connection.execute(
                "SELECT * FROM user_stats WHERE guild_id = ? AND user_id = ?",
                (event["guild_id"], participant["user_id"]),
            ).fetchone()
            if row is None:
                self._connection.execute(
                    """
                    INSERT INTO user_stats (id, guild_id, user_id, user_name, attended, maybe, declined, no_show, updated_at)
                    VALUES (?, ?, ?, ?, 0, 0, 0, 0, ?)
                    """,
                    (uuid4().hex, event["guild_id"], participant["user_id"], participant["user_name"], now),
                )
                row = self._connection.execute(
                    "SELECT * FROM user_stats WHERE guild_id = ? AND user_id = ?",
                    (event["guild_id"], participant["user_id"]),
                ).fetchone()
            attended = row["attended"]
            maybe = row["maybe"]
            declined = row["declined"]
            no_show = row["no_show"]
            if category == "signup":
                attended += 1
            elif category == "maybe":
                maybe += 1
            else:
                declined += 1
            self._connection.execute(
                """
                UPDATE user_stats
                SET user_name = ?, attended = ?, maybe = ?, declined = ?, no_show = ?, updated_at = ?
                WHERE guild_id = ? AND user_id = ?
                """,
                (participant["user_name"], attended, maybe, declined, no_show, now, event["guild_id"], participant["user_id"]),
            )

    def _calculate_next_occurrence(self, current: datetime, pattern: str, interval_value: int) -> datetime:
        if pattern == "DAILY":
            return current + timedelta(days=interval_value)
        if pattern == "WEEKLY":
            return current + timedelta(weeks=interval_value)
        if pattern == "BIWEEKLY":
            return current + timedelta(weeks=2 * interval_value)
        if pattern == "MONTHLY":
            month = current.month - 1 + interval_value
            year = current.year + month // 12
            month = month % 12 + 1
            day = min(current.day, [31, 29 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month - 1])
            return current.replace(year=year, month=month, day=day)
        return current + timedelta(weeks=1)
