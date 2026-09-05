"""DB-backed link/domain blacklist for 25VID Event Scheduler.

Table layout  (Link blacklist)
──────────────────────────────────────────────────────────────
  id            INTEGER   PK AUTOINCREMENT
  pattern       TEXT      NOT NULL  — domain, URL fragment, or full URL to block
                                      stored lowercase; matched against full link/domain tokens
  reason        TEXT                — optional description
  added_by_id   TEXT      NOT NULL
  added_by_name TEXT      NOT NULL
  added_at      TEXT      NOT NULL  — ISO-8601 UTC

Manual insertion example (SQLite CLI or DB Browser for SQLite):
    INSERT INTO "Link blacklist"
      (pattern, reason, added_by_id, added_by_name, added_at)
  VALUES ('evil.com', 'Phishing site', 'SYSTEM', 'Manual Import',
          datetime('now'));
"""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
from urllib.parse import urlsplit
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, cast

import discord

from .error_reporting import report_interaction_error

LOGGER = logging.getLogger("event_scheduler.link_blacklist")

LINK_BLACKLIST_TABLE_NAME = "Link blacklist"
LINK_BLACKLIST_TABLE = '"Link blacklist"'
LEGACY_LINK_BLACKLIST_TABLE_NAME = "link_blacklist"

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {LINK_BLACKLIST_TABLE} (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    pattern       TEXT    NOT NULL,
    reason        TEXT,
    added_by_id   TEXT    NOT NULL,
    added_by_name TEXT    NOT NULL,
    added_at      TEXT    NOT NULL,
    UNIQUE(pattern)
);
CREATE INDEX IF NOT EXISTS idx_link_blacklist_guild
    ON {LINK_BLACKLIST_TABLE}(pattern);
"""

PAGE_SIZE = 10
_URL_RE = re.compile(r"https?://[^\s<>()]+", re.IGNORECASE)
_BARE_LINK_RE = re.compile(r"\b(?:[a-z0-9-]+\.)+[a-z]{2,}(?:/[^\s<>()]*)?\b", re.IGNORECASE)
_TRAILING_PUNCTUATION = ".,!?;:)]}'\""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _to_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _trim_link_token(value: str) -> str:
    return value.strip().rstrip(_TRAILING_PUNCTUATION).lower()


def _normalize_candidate_values(raw: str) -> set[str]:
    """Build comparable full-pattern values from a raw message token."""
    token = _trim_link_token(raw)
    if not token:
        return set()

    values: set[str] = {token}

    # Extract host/path variants so admins can blacklist host-only or host+path patterns.
    parsed = urlsplit(token if token.startswith(("http://", "https://")) else f"https://{token}")
    host = (parsed.netloc or "").lower().rstrip(".")
    path = parsed.path or ""
    if host:
        values.add(host)
        values.add(f"{host}{path}")
        if path == "/":
            values.add(host)
    return {candidate.rstrip("/") for candidate in values if candidate.rstrip("/")}


def _extract_message_link_tokens(text: str) -> set[str]:
    """Return normalized whole-link tokens from message text for exact matching."""
    tokens: set[str] = set()
    for match in _URL_RE.finditer(text):
        tokens.update(_normalize_candidate_values(match.group(0)))
    for match in _BARE_LINK_RE.finditer(text):
        tokens.update(_normalize_candidate_values(match.group(0)))
    return tokens


@dataclass(slots=True)
class LinkBlacklistEntry:
    id: int
    pattern: str
    reason: str | None
    added_by_id: str
    added_by_name: str
    added_at: str


# ─────────────────────────────────────────────────────────────────────────────
# Storage
# ─────────────────────────────────────────────────────────────────────────────

class LinkBlacklistDatabase:
    """Manages per-guild link/domain blacklists stored in SQLite."""

    def __init__(self, path: str) -> None:
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._lock = asyncio.Lock()

    async def setup(self) -> None:
        async with self._lock:
            self._migrate_legacy_table_if_needed()
            self._migrate_legacy_columns_if_needed()
            self._conn.executescript(_SCHEMA)
            self._conn.commit()

    async def close(self) -> None:
        async with self._lock:
            self._conn.close()

    # ── CRUD ─────────────────────────────────────────────────────────────────

    async def add(
        self,
        guild_id: str,
        pattern: str,
        added_by_id: str,
        added_by_name: str,
        reason: str | None = None,
    ) -> LinkBlacklistEntry:
        """Add a pattern. Raises ValueError if already present."""
        pattern = pattern.strip().lower()
        if not pattern:
            raise ValueError("Pattern cannot be empty.")
        async with self._lock:
            existing = self._conn.execute(
                f"SELECT 1 FROM {LINK_BLACKLIST_TABLE} WHERE pattern = ?",
                (pattern,),
            ).fetchone()
            if existing:
                raise ValueError(f"`{pattern}` is already in the link blacklist.")
            cursor = self._conn.execute(
                f"""INSERT INTO {LINK_BLACKLIST_TABLE}
                   (pattern, reason, added_by_id, added_by_name, added_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (pattern, reason, added_by_id, added_by_name, _to_iso(_utc_now())),
            )
            self._conn.commit()
            row = self._conn.execute(
                f"SELECT * FROM {LINK_BLACKLIST_TABLE} WHERE id = ?", (cursor.lastrowid,)
            ).fetchone()
            return self._row_to_entry(row)

    async def remove(self, guild_id: str, pattern: str) -> bool:
        """Remove a pattern. Returns True if it existed."""
        pattern = pattern.strip().lower()
        async with self._lock:
            cursor = self._conn.execute(
                f"DELETE FROM {LINK_BLACKLIST_TABLE} WHERE pattern = ?",
                (pattern,),
            )
            self._conn.commit()
        return cursor.rowcount > 0

    async def count(self, guild_id: str) -> int:
        async with self._lock:
            row = self._conn.execute(
                f"SELECT COUNT(*) FROM {LINK_BLACKLIST_TABLE}"
            ).fetchone()
        return int(row[0]) if row else 0

    async def list_page(
        self, guild_id: str, page: int = 0, page_size: int = PAGE_SIZE
    ) -> list[LinkBlacklistEntry]:
        """Return one page of entries (0-indexed page number), newest first."""
        offset = page * page_size
        async with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM {LINK_BLACKLIST_TABLE} "
                "ORDER BY added_at DESC LIMIT ? OFFSET ?",
                (page_size, offset),
            ).fetchall()
        return [self._row_to_entry(r) for r in rows]

    async def check_message(self, guild_id: str, text: str) -> str | None:
        """Return the first blacklisted pattern found in *text* by whole-pattern match."""
        async with self._lock:
            rows = self._conn.execute(
                f"SELECT pattern FROM {LINK_BLACKLIST_TABLE}"
            ).fetchall()
        if not rows:
            return None
        message_tokens = _extract_message_link_tokens(text)
        if not message_tokens:
            return None
        for row in rows:
            pattern = _trim_link_token(row["pattern"])
            if pattern and pattern in message_tokens:
                return pattern
        return None

    def _migrate_legacy_table_if_needed(self) -> None:
        unit_exists = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
            (LINK_BLACKLIST_TABLE_NAME,),
        ).fetchone()
        legacy_exists = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
            (LEGACY_LINK_BLACKLIST_TABLE_NAME,),
        ).fetchone()
        if unit_exists or not legacy_exists:
            return
        self._conn.execute(
            f'ALTER TABLE {LEGACY_LINK_BLACKLIST_TABLE_NAME} RENAME TO "{LINK_BLACKLIST_TABLE_NAME}"'
        )

    def _migrate_legacy_columns_if_needed(self) -> None:
        columns = {
            str(row[1]) for row in self._conn.execute(
                f'PRAGMA table_info("{LINK_BLACKLIST_TABLE_NAME}")'
            ).fetchall()
        }
        if not columns or "guild_id" not in columns:
            return

        self._conn.executescript(
            f'''
            DROP TABLE IF EXISTS link_blacklist_global_new;
            CREATE TABLE link_blacklist_global_new (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                pattern       TEXT    NOT NULL,
                reason        TEXT,
                added_by_id   TEXT    NOT NULL,
                added_by_name TEXT    NOT NULL,
                added_at      TEXT    NOT NULL,
                UNIQUE(pattern)
            );

            INSERT OR IGNORE INTO link_blacklist_global_new (pattern, reason, added_by_id, added_by_name, added_at)
            SELECT
                pattern,
                reason,
                added_by_id,
                added_by_name,
                MAX(added_at)
            FROM {LINK_BLACKLIST_TABLE}
            GROUP BY pattern;

            DROP TABLE {LINK_BLACKLIST_TABLE};
            ALTER TABLE link_blacklist_global_new RENAME TO "{LINK_BLACKLIST_TABLE_NAME}";
            '''
        )

    # ── Internal ─────────────────────────────────────────────────────────────

    @staticmethod
    def _row_to_entry(row: Any) -> LinkBlacklistEntry:
        return LinkBlacklistEntry(
            id=row["id"],
            pattern=row["pattern"],
            reason=row["reason"],
            added_by_id=row["added_by_id"],
            added_by_name=row["added_by_name"],
            added_at=row["added_at"],
        )


# ─────────────────────────────────────────────────────────────────────────────
# Paginated v2 LayoutView
# ─────────────────────────────────────────────────────────────────────────────

class _PrevPageButton(discord.ui.Button["LinkBlacklistView"]):
    def __init__(self, disabled: bool) -> None:
        super().__init__(
            label="◀ Previous",
            style=discord.ButtonStyle.secondary,
            custom_id="link_bl_prev",
            disabled=disabled,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = cast(LinkBlacklistView, self.view)
        await view._turn_page(interaction, view._page - 1)


class _NextPageButton(discord.ui.Button["LinkBlacklistView"]):
    def __init__(self, disabled: bool) -> None:
        super().__init__(
            label="Next ▶",
            style=discord.ButtonStyle.secondary,
            custom_id="link_bl_next",
            disabled=disabled,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = cast(LinkBlacklistView, self.view)
        await view._turn_page(interaction, view._page + 1)


class LinkBlacklistView(discord.ui.LayoutView):
    """Paginated v2 LayoutView for browsing the link blacklist."""

    def __init__(
        self,
        db: LinkBlacklistDatabase,
        guild_id: str,
        entries: list[LinkBlacklistEntry],
        page: int,
        total: int,
        page_size: int = PAGE_SIZE,
    ) -> None:
        super().__init__(timeout=180)
        self._db = db
        self._guild_id = guild_id
        self._page = page
        self._total = total
        self._page_size = page_size
        self._build(entries)

    def _build(self, entries: list[LinkBlacklistEntry]) -> None:
        self.clear_items()
        total_pages = max(1, (self._total + self._page_size - 1) // self._page_size)
        at_first = self._page == 0
        at_last = (self._page + 1) * self._page_size >= self._total

        if not entries:
            content = "*No blacklisted links have been added yet.*"
        else:
            lines: list[str] = []
            start_num = self._page * self._page_size + 1
            for i, entry in enumerate(entries):
                reason_suffix = f"\n  ↳ *{entry.reason}*" if entry.reason else ""
                date_str = entry.added_at[:10]
                lines.append(
                    f"`{start_num + i}.` `{entry.pattern}`{reason_suffix}\n"
                    f"  ↳ Added by **{entry.added_by_name}** on {date_str}"
                )
            content = "\n\n".join(lines)

        container = cast(
            "discord.ui.Container[Any]",
            discord.ui.Container(accent_colour=0xE74C3C),
        )
        entry_word = "entry" if self._total == 1 else "entries"
        container.add_item(discord.ui.TextDisplay(
            f"# 🚫 Link Blacklist\n"
            f"**Page {self._page + 1} of {total_pages}** · {self._total} {entry_word}\n\n"
            f"{content}"
        ))
        container.add_item(discord.ui.Separator())

        row = cast("discord.ui.ActionRow[Any]", discord.ui.ActionRow())
        row.add_item(_PrevPageButton(disabled=at_first))
        row.add_item(_NextPageButton(disabled=at_last))
        container.add_item(row)

        self.add_item(container)
        for nested in self.walk_children():
            setattr(nested, "_view", self)

    async def _turn_page(self, interaction: discord.Interaction, new_page: int) -> None:
        entries = await self._db.list_page(self._guild_id, new_page, self._page_size)
        self._page = new_page
        self._build(entries)
        try:
            await interaction.response.edit_message(view=self)
        except discord.HTTPException as exc:
            LOGGER.error("LinkBlacklistView page turn error: %s", exc)

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item[Any],
    ) -> None:
        await report_interaction_error(
            interaction,
            error,
            logger=LOGGER,
            scope="link-blacklist-view",
            item=item,
        )
