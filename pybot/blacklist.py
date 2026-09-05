from __future__ import annotations

import asyncio
import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, cast

import discord

from .error_reporting import report_interaction_error

if TYPE_CHECKING:
    from .bot_app import SchedulerBot

LOGGER = logging.getLogger("event_scheduler.blacklist")


PAGE_SIZE = 10
UNIT_BLACKLIST_TABLE_NAME = "Unit blacklist"
UNIT_BLACKLIST_TABLE = '"Unit blacklist"'
LEGACY_BLACKLIST_TABLE_NAME = "blacklist"
USER_BLACKLIST_TABLE = '"User blacklist"'
USER_BLACKLIST_APPEALABLE = "Appealable"
USER_BLACKLIST_UNAPPEALABLE = "Unappealable"
USER_BLACKLIST_AUTO_REASON = "Auto-created from linked user blacklist records"


def _is_snowflake(value: str) -> bool:
    return value.isdigit() and 17 <= len(value) <= 19


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _to_iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


@dataclass(slots=True)
class BlacklistEntry:
    id: int
    guild_id: str
    target_id: str
    target_type: str  # "user" or "unit"
    reason: str | None
    added_by_id: str
    added_by_name: str
    added_at: str
    unit_name: str | None = None


@dataclass(slots=True)
class UserBlacklistEntry:
    scope_guild_id: str
    unit_guild_id: str
    user_id: str
    username: str
    user_display_name: str
    reason: str | None
    added_by_user_id: str
    added_by_name: str
    added_at: str
    appealability: str


class BlacklistDatabase:
    """Manages per-guild user and unit blacklists."""

    def __init__(self, path: str) -> None:
        self._connection = sqlite3.connect(path, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys = ON")
        self._lock = asyncio.Lock()

    async def setup(self) -> None:
        async with self._lock:
            self._connection.executescript(
                f"""
                CREATE TABLE IF NOT EXISTS {USER_BLACKLIST_TABLE} (
                    "Blacklist Scope Guild ID" TEXT NOT NULL,
                    "Unit Guild ID" TEXT,
                    "User ID" TEXT NOT NULL,
                    "Username" TEXT NOT NULL DEFAULT '',
                    "User Displayname" TEXT NOT NULL DEFAULT '',
                    "Reason" TEXT,
                    "Added By User ID" TEXT NOT NULL,
                    "Added By Name" TEXT NOT NULL,
                    "Date they were added" TEXT NOT NULL,
                    "Blacklist Appealable or Unappealable" TEXT NOT NULL DEFAULT '{USER_BLACKLIST_APPEALABLE}'
                        CHECK("Blacklist Appealable or Unappealable" IN ('{USER_BLACKLIST_APPEALABLE}', '{USER_BLACKLIST_UNAPPEALABLE}')),
                    UNIQUE("Blacklist Scope Guild ID", "User ID")
                );

                CREATE INDEX IF NOT EXISTS idx_user_blacklist_scope_unit
                    ON {USER_BLACKLIST_TABLE}("Blacklist Scope Guild ID", "Unit Guild ID");
                """
            )
            self._ensure_user_blacklist_columns()
            self._migrate_user_blacklist_rows()
            self._ensure_unit_blacklist_schema()
            self._sync_unit_entries_from_user_rows()
            self._connection.commit()

    async def close(self) -> None:
        async with self._lock:
            self._connection.close()

    # ------------------------------------------------------------------
    # Add / remove
    # ------------------------------------------------------------------

    async def add(
        self,
        guild_id: str,
        target_id: str,
        target_type: str,
        added_by_id: str,
        added_by_name: str,
        reason: str | None = None,
        *,
        username: str | None = None,
        user_display_name: str | None = None,
        appealability: str = USER_BLACKLIST_APPEALABLE,
        unit_guild_id: str | None = None,
    ) -> BlacklistEntry:
        """Add a user or unit to the blacklist. Returns the new entry.
        Raises ValueError if the target is already blacklisted."""
        if target_type not in ("user", "unit"):
            raise ValueError(f"Invalid target_type '{target_type}'. Must be 'user' or 'unit'.")
        if not _is_snowflake(target_id):
            raise ValueError("Target ID must be a valid Discord snowflake (17–19 digit numeric ID).")
        if reason is not None and len(reason) > 512:
            raise ValueError("Reason must be 512 characters or fewer.")
        if appealability not in (USER_BLACKLIST_APPEALABLE, USER_BLACKLIST_UNAPPEALABLE):
            raise ValueError("Appealability must be either 'Appealable' or 'Unappealable'.")
        async with self._lock:
            now = _to_iso(_utc_now())
            if target_type == "unit":
                existing_unit = self._connection.execute(
                    f'SELECT 1 FROM {UNIT_BLACKLIST_TABLE} WHERE "Unit Guild ID" = ?',
                    (target_id,),
                ).fetchone()
                if existing_unit:
                    raise ValueError(f"Unit {target_id} is already blacklisted in guild {guild_id}.")
                cursor = self._connection.execute(
                    '''
                    INSERT INTO "Unit blacklist" (
                        "Unit Guild ID",
                        "Unit Name",
                        "Reason",
                        "Added By User ID",
                        "Added By Name",
                        "Date Added",
                        "Appealable or Unappealable"
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ''',
                    (target_id, target_id, reason, added_by_id, added_by_name, now, appealability),
                )
                self._connection.commit()
                row = self._connection.execute(
                    f'SELECT * FROM {UNIT_BLACKLIST_TABLE} WHERE id = ?',
                    (cursor.lastrowid,),
                ).fetchone()
                return self._unit_row_to_entry(row)

            existing_user = self._connection.execute(
                f'SELECT 1 FROM {USER_BLACKLIST_TABLE} WHERE "User ID" = ?',
                (target_id,),
            ).fetchone()
            if existing_user:
                raise ValueError(f"User {target_id} is already blacklisted.")

            if target_type == "user":
                linked_unit_guild_id = unit_guild_id.strip() if unit_guild_id and unit_guild_id.strip() else guild_id
                self._upsert_user_blacklist_entry(
                    scope_guild_id=guild_id,
                    unit_guild_id=linked_unit_guild_id,
                    user_id=target_id,
                    username=(username or "").strip(),
                    user_display_name=(user_display_name or "").strip(),
                    reason=reason,
                    added_by_user_id=added_by_id,
                    added_by_name=added_by_name,
                    added_at=now,
                    appealability=appealability,
                )
                self._ensure_unit_entry(
                    scope_guild_id=guild_id,
                    unit_guild_id=linked_unit_guild_id,
                    added_by_id=added_by_id,
                    added_by_name=added_by_name,
                    added_at=now,
                    appealability=appealability,
                )
            self._connection.commit()
            return BlacklistEntry(
                id=0,
                guild_id=guild_id,
                target_id=target_id,
                target_type="user",
                reason=reason,
                added_by_id=added_by_id,
                added_by_name=added_by_name,
                added_at=now,
            )

    async def remove(
        self,
        guild_id: str,
        target_id: str,
        target_type: str,
    ) -> bool:
        """Remove a user or unit from the blacklist. Returns True if removed, False if not found."""
        if target_type not in ("user", "unit"):
            raise ValueError(f"Invalid target_type '{target_type}'. Must be 'user' or 'unit'.")
        async with self._lock:
            if target_type == "user":
                cursor = self._connection.execute(
                    f"DELETE FROM {USER_BLACKLIST_TABLE} WHERE \"User ID\" = ?",
                    (target_id,),
                )
            else:
                cursor = self._connection.execute(
                    f'DELETE FROM {UNIT_BLACKLIST_TABLE} WHERE "Unit Guild ID" = ?',
                    (target_id,),
                )
                self._connection.execute(
                    f"UPDATE {USER_BLACKLIST_TABLE} SET \"Unit Guild ID\" = NULL WHERE \"Unit Guild ID\" = ?",
                    (target_id,),
                )
            self._connection.commit()
            return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------

    async def is_blacklisted(
        self,
        guild_id: str,
        target_id: str,
        target_type: str,
    ) -> bool:
        """Check whether a user or unit is blacklisted in the given guild."""
        async with self._lock:
            if target_type == "user":
                row = self._connection.execute(
                    f'SELECT 1 FROM {USER_BLACKLIST_TABLE} WHERE "User ID" = ?',
                    (target_id,),
                ).fetchone()
            else:
                row = self._connection.execute(
                    f'SELECT 1 FROM {UNIT_BLACKLIST_TABLE} WHERE "Unit Guild ID" = ?',
                    (target_id,),
                ).fetchone()
            return row is not None

    async def get_entry(
        self,
        guild_id: str,
        target_id: str,
        target_type: str,
    ) -> BlacklistEntry | None:
        """Fetch a single blacklist entry, or None if not present."""
        async with self._lock:
            if target_type == "user":
                row = self._connection.execute(
                    f'SELECT * FROM {USER_BLACKLIST_TABLE} WHERE "User ID" = ?',
                    (target_id,),
                ).fetchone()
                return self._user_row_to_entry(guild_id, row) if row else None
            row = self._connection.execute(
                f'SELECT * FROM {UNIT_BLACKLIST_TABLE} WHERE "Unit Guild ID" = ?',
                (target_id,),
            ).fetchone()
            return self._unit_row_to_entry(row) if row else None

    async def list_entries(
        self,
        guild_id: str,
        target_type: str | None = None,
    ) -> list[BlacklistEntry]:
        """Return all blacklist entries for a guild, optionally filtered by type."""
        async with self._lock:
            if target_type is not None:
                if target_type not in ("user", "unit"):
                    raise ValueError(f"Invalid target_type '{target_type}'. Must be 'user' or 'unit'.")
                if target_type == "user":
                    rows = self._connection.execute(
                        f'SELECT * FROM {USER_BLACKLIST_TABLE} ORDER BY "Date they were added" DESC',
                    ).fetchall()
                    return [self._user_row_to_entry(guild_id, r) for r in rows]
                rows = self._connection.execute(
                    f'SELECT * FROM {UNIT_BLACKLIST_TABLE} ORDER BY "Date Added" DESC',
                ).fetchall()
                return [self._unit_row_to_entry(r) for r in rows]
            else:
                user_rows = self._connection.execute(
                    f'SELECT * FROM {USER_BLACKLIST_TABLE} ORDER BY "Date they were added" DESC',
                ).fetchall()
                unit_rows = self._connection.execute(f'SELECT * FROM {UNIT_BLACKLIST_TABLE} ORDER BY "Date Added" DESC').fetchall()
                entries = [self._user_row_to_entry(guild_id, r) for r in user_rows]
                entries.extend(self._unit_row_to_entry(r) for r in unit_rows)
                entries.sort(key=lambda entry: (entry.target_type, entry.added_at), reverse=True)
                return entries

    async def count(self, guild_id: str, target_type: str | None = None) -> int:
        """Return blacklist entry count for a guild, optionally filtered by type."""
        async with self._lock:
            if target_type is not None:
                if target_type not in ("user", "unit"):
                    raise ValueError(f"Invalid target_type '{target_type}'. Must be 'user' or 'unit'.")
                if target_type == "user":
                    row = self._connection.execute(
                        f'SELECT COUNT(*) FROM {USER_BLACKLIST_TABLE}',
                    ).fetchone()
                else:
                    row = self._connection.execute(f'SELECT COUNT(*) FROM {UNIT_BLACKLIST_TABLE}').fetchone()
            else:
                user_count_row = self._connection.execute(
                    f'SELECT COUNT(*) FROM {USER_BLACKLIST_TABLE}',
                ).fetchone()
                unit_count_row = self._connection.execute(f'SELECT COUNT(*) FROM {UNIT_BLACKLIST_TABLE}').fetchone()
                return int(user_count_row[0]) + int(unit_count_row[0])
        return int(row[0]) if row else 0

    async def list_page(
        self,
        guild_id: str,
        page: int = 0,
        page_size: int = PAGE_SIZE,
        target_type: str | None = None,
    ) -> list[BlacklistEntry]:
        """Return one page of blacklist entries (0-indexed page number)."""
        if page < 0:
            return []
        entries = await self.list_entries(guild_id, target_type=target_type)
        offset = page * page_size
        return entries[offset:offset + page_size]

    async def clear(
        self,
        guild_id: str,
        target_type: str | None = None,
    ) -> int:
        """Remove all blacklist entries for a guild. Returns the number of rows deleted."""
        async with self._lock:
            if target_type is not None:
                if target_type not in ("user", "unit"):
                    raise ValueError(f"Invalid target_type '{target_type}'. Must be 'user' or 'unit'.")
                if target_type == "user":
                    cursor = self._connection.execute(
                        f"DELETE FROM {USER_BLACKLIST_TABLE}",
                    )
                else:
                    cursor = self._connection.execute(f"DELETE FROM {UNIT_BLACKLIST_TABLE}")
                    self._connection.execute(
                        f"UPDATE {USER_BLACKLIST_TABLE} SET \"Unit Guild ID\" = NULL WHERE \"Unit Guild ID\" IS NOT NULL",
                    )
            else:
                unit_cursor = self._connection.execute(f"DELETE FROM {UNIT_BLACKLIST_TABLE}")
                self._connection.execute(
                    f"DELETE FROM {USER_BLACKLIST_TABLE}",
                )
                cursor = unit_cursor
            self._connection.commit()
            return cursor.rowcount

    async def list_known_unit_ids(
        self,
        guild_id: str,
        current: str = "",
        limit: int = 25,
    ) -> list[str]:
        needle = current.strip().lower()
        async with self._lock:
            values = {
                guild_id,
                *[
                    str(row[0])
                    for row in self._connection.execute(
                        f'SELECT "Unit Guild ID" FROM {UNIT_BLACKLIST_TABLE} ORDER BY "Unit Guild ID"',
                    ).fetchall()
                ],
                *[
                    str(row[0])
                    for row in self._connection.execute(
                        f"SELECT DISTINCT COALESCE(NULLIF(\"Unit Guild ID\", ''), \"Blacklist Scope Guild ID\") FROM {USER_BLACKLIST_TABLE}",
                    ).fetchall()
                ],
            }
        ordered = sorted(value for value in values if value)
        if needle:
            ordered = [value for value in ordered if needle in value.lower()]
        return ordered[:limit]

    async def list_users_for_unit(
        self,
        guild_id: str,
        unit_guild_id: str,
    ) -> list[UserBlacklistEntry]:
        mapping = await self.list_users_for_units(guild_id, [unit_guild_id])
        return mapping.get(unit_guild_id, [])

    async def list_users_for_units(
        self,
        guild_id: str,
        unit_guild_ids: list[str],
    ) -> dict[str, list[UserBlacklistEntry]]:
        normalized_ids = [unit_id for unit_id in dict.fromkeys(unit_guild_ids) if unit_id]
        if not normalized_ids:
            return {}
        placeholders = ", ".join("?" for _ in normalized_ids)
        query = (
            f"SELECT * FROM {USER_BLACKLIST_TABLE} "
            f"WHERE COALESCE(NULLIF(\"Unit Guild ID\", ''), \"Blacklist Scope Guild ID\") IN ({placeholders}) "
            f"ORDER BY \"Date they were added\" DESC"
        )
        async with self._lock:
            rows = self._connection.execute(query, (*normalized_ids,)).fetchall()
        grouped = {unit_id: [] for unit_id in normalized_ids}
        for row in rows:
            entry = self._row_to_user_blacklist_entry(row)
            grouped.setdefault(entry.unit_guild_id, []).append(entry)
        return grouped

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _unit_row_to_entry(row: Any) -> BlacklistEntry:
        return BlacklistEntry(
            id=row["id"],
            guild_id="",
            target_id=row["Unit Guild ID"],
            target_type="unit",
            reason=row["Reason"],
            added_by_id=row["Added By User ID"],
            added_by_name=row["Added By Name"],
            added_at=row["Date Added"],
            unit_name=row["Unit Name"],
        )

    @staticmethod
    def _user_row_to_entry(guild_id: str, row: Any) -> BlacklistEntry:
        return BlacklistEntry(
            id=0,
            guild_id=row["Blacklist Scope Guild ID"],
            target_id=row["User ID"],
            target_type="user",
            reason=row["Reason"],
            added_by_id=row["Added By User ID"],
            added_by_name=row["Added By Name"],
            added_at=row["Date they were added"],
        )

    @staticmethod
    def _row_to_user_blacklist_entry(row: Any) -> UserBlacklistEntry:
        unit_guild_id = row["Unit Guild ID"] or row["Blacklist Scope Guild ID"]
        return UserBlacklistEntry(
            scope_guild_id=row["Blacklist Scope Guild ID"],
            unit_guild_id=unit_guild_id,
            user_id=row["User ID"],
            username=row["Username"],
            user_display_name=row["User Displayname"],
            reason=row["Reason"],
            added_by_user_id=row["Added By User ID"],
            added_by_name=row["Added By Name"],
            added_at=row["Date they were added"],
            appealability=row["Blacklist Appealable or Unappealable"],
        )

    def _get_table_columns(self, table_name: str) -> set[str]:
        rows = self._connection.execute(f'PRAGMA table_info("{table_name}")').fetchall()
        return {str(row[1]) for row in rows}

    def _ensure_user_blacklist_columns(self) -> None:
        columns = self._get_table_columns("User blacklist")
        if not columns:
            return
        if "Unit Guild ID" not in columns:
            self._connection.execute(f'ALTER TABLE {USER_BLACKLIST_TABLE} ADD COLUMN "Unit Guild ID" TEXT')
        if "Username" not in columns:
            self._connection.execute(f"ALTER TABLE {USER_BLACKLIST_TABLE} ADD COLUMN \"Username\" TEXT NOT NULL DEFAULT ''")
        if "User Displayname" not in columns:
            self._connection.execute(f"ALTER TABLE {USER_BLACKLIST_TABLE} ADD COLUMN \"User Displayname\" TEXT NOT NULL DEFAULT ''")
        if "Blacklist Appealable or Unappealable" not in columns:
            self._connection.execute(
                f"ALTER TABLE {USER_BLACKLIST_TABLE} ADD COLUMN \"Blacklist Appealable or Unappealable\" TEXT NOT NULL DEFAULT '{USER_BLACKLIST_APPEALABLE}'"
            )

    def _migrate_user_blacklist_rows(self) -> None:
        legacy_columns = self._get_table_columns(LEGACY_BLACKLIST_TABLE_NAME)
        if "target_type" not in legacy_columns:
            return
        self._connection.execute(
            f'''
            INSERT OR IGNORE INTO {USER_BLACKLIST_TABLE} (
                "Blacklist Scope Guild ID",
                "Unit Guild ID",
                "User ID",
                "Username",
                "User Displayname",
                "Reason",
                "Added By User ID",
                "Added By Name",
                "Date they were added",
                "Blacklist Appealable or Unappealable"
            )
            SELECT
                guild_id,
                guild_id,
                target_id,
                '',
                '',
                reason,
                added_by_id,
                added_by_name,
                added_at,
                ?
            FROM {LEGACY_BLACKLIST_TABLE_NAME}
            WHERE target_type = 'user'
            ''',
            (USER_BLACKLIST_APPEALABLE,),
        )

    def _ensure_unit_blacklist_schema(self) -> None:
        columns = self._get_table_columns(UNIT_BLACKLIST_TABLE_NAME)
        if columns:
            self._ensure_unit_blacklist_index()
            return

        legacy_columns = self._get_table_columns(LEGACY_BLACKLIST_TABLE_NAME)
        if not legacy_columns:
            self._create_unit_blacklist_table()
            return

        if "target_type" in legacy_columns:
            self._connection.executescript(
                f'''
                DROP TABLE IF EXISTS blacklist_unit_new;
                CREATE TABLE blacklist_unit_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    "Unit Guild ID" TEXT NOT NULL,
                    "Unit Name" TEXT NOT NULL,
                    "Reason" TEXT,
                    "Added By User ID" TEXT NOT NULL,
                    "Added By Name" TEXT NOT NULL,
                    "Date Added" TEXT NOT NULL,
                    "Appealable or Unappealable" TEXT NOT NULL DEFAULT '{USER_BLACKLIST_APPEALABLE}'
                        CHECK("Appealable or Unappealable" IN ('{USER_BLACKLIST_APPEALABLE}', '{USER_BLACKLIST_UNAPPEALABLE}')),
                    UNIQUE("Unit Guild ID")
                );

                INSERT OR IGNORE INTO blacklist_unit_new (
                    "Unit Guild ID",
                    "Unit Name",
                    "Reason",
                    "Added By User ID",
                    "Added By Name",
                    "Date Added",
                    "Appealable or Unappealable"
                )
                SELECT
                    target_id,
                    target_id,
                    reason,
                    added_by_id,
                    added_by_name,
                    added_at,
                    '{USER_BLACKLIST_APPEALABLE}'
                FROM {LEGACY_BLACKLIST_TABLE_NAME}
                WHERE target_type = 'unit';

                DROP TABLE {LEGACY_BLACKLIST_TABLE_NAME};
                ALTER TABLE blacklist_unit_new RENAME TO "{UNIT_BLACKLIST_TABLE_NAME}";

                CREATE INDEX IF NOT EXISTS idx_unit_blacklist_unit_guild_id
                    ON {UNIT_BLACKLIST_TABLE}("Unit Guild ID");
                '''
            )
            return

        required = {
            "id",
            "Unit Guild ID",
            "Unit Name",
            "Reason",
            "Added By User ID",
            "Added By Name",
            "Date Added",
            "Appealable or Unappealable",
        }
        if required.issubset(legacy_columns):
            self._connection.execute(
                f'ALTER TABLE {LEGACY_BLACKLIST_TABLE_NAME} RENAME TO "{UNIT_BLACKLIST_TABLE_NAME}"'
            )
            self._ensure_unit_blacklist_index()
            return

        if not required.issubset(legacy_columns):
            self._connection.executescript(
                f'''
                DROP TABLE IF EXISTS blacklist_unit_new;
                CREATE TABLE blacklist_unit_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    "Unit Guild ID" TEXT NOT NULL,
                    "Unit Name" TEXT NOT NULL,
                    "Reason" TEXT,
                    "Added By User ID" TEXT NOT NULL,
                    "Added By Name" TEXT NOT NULL,
                    "Date Added" TEXT NOT NULL,
                    "Appealable or Unappealable" TEXT NOT NULL DEFAULT '{USER_BLACKLIST_APPEALABLE}'
                        CHECK("Appealable or Unappealable" IN ('{USER_BLACKLIST_APPEALABLE}', '{USER_BLACKLIST_UNAPPEALABLE}')),
                    UNIQUE("Unit Guild ID")
                );
                DROP TABLE {LEGACY_BLACKLIST_TABLE_NAME};
                ALTER TABLE blacklist_unit_new RENAME TO "{UNIT_BLACKLIST_TABLE_NAME}";
                CREATE INDEX IF NOT EXISTS idx_unit_blacklist_unit_guild_id
                    ON {UNIT_BLACKLIST_TABLE}("Unit Guild ID");
                '''
            )
            return

        self._ensure_unit_blacklist_index()

    def _create_unit_blacklist_table(self) -> None:
        self._connection.executescript(
            f'''
            CREATE TABLE IF NOT EXISTS {UNIT_BLACKLIST_TABLE} (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                "Unit Guild ID" TEXT NOT NULL,
                "Unit Name" TEXT NOT NULL,
                "Reason" TEXT,
                "Added By User ID" TEXT NOT NULL,
                "Added By Name" TEXT NOT NULL,
                "Date Added" TEXT NOT NULL,
                "Appealable or Unappealable" TEXT NOT NULL DEFAULT '{USER_BLACKLIST_APPEALABLE}'
                    CHECK("Appealable or Unappealable" IN ('{USER_BLACKLIST_APPEALABLE}', '{USER_BLACKLIST_UNAPPEALABLE}')),
                UNIQUE("Unit Guild ID")
            );

            CREATE INDEX IF NOT EXISTS idx_unit_blacklist_unit_guild_id
                ON {UNIT_BLACKLIST_TABLE}("Unit Guild ID");
            '''
        )

    def _ensure_unit_blacklist_index(self) -> None:
        self._connection.execute(
            f'CREATE INDEX IF NOT EXISTS idx_unit_blacklist_unit_guild_id ON {UNIT_BLACKLIST_TABLE}("Unit Guild ID")'
        )

    def _sync_unit_entries_from_user_rows(self) -> None:
        rows = self._connection.execute(
            f'''
            SELECT
                "Blacklist Scope Guild ID" AS scope_guild_id,
                COALESCE(NULLIF("Unit Guild ID", ''), "Blacklist Scope Guild ID") AS unit_guild_id,
                MIN("Added By User ID") AS added_by_id,
                MIN("Added By Name") AS added_by_name,
                MIN("Date they were added") AS added_at
            FROM {USER_BLACKLIST_TABLE}
            GROUP BY "Blacklist Scope Guild ID", COALESCE(NULLIF("Unit Guild ID", ''), "Blacklist Scope Guild ID")
            '''
        ).fetchall()
        for row in rows:
            self._ensure_unit_entry(
                scope_guild_id=row["scope_guild_id"],
                unit_guild_id=row["unit_guild_id"],
                added_by_id=row["added_by_id"],
                added_by_name=row["added_by_name"],
                added_at=row["added_at"],
                appealability=USER_BLACKLIST_APPEALABLE,
            )

    def _upsert_user_blacklist_entry(
        self,
        *,
        scope_guild_id: str,
        unit_guild_id: str,
        user_id: str,
        username: str,
        user_display_name: str,
        reason: str | None,
        added_by_user_id: str,
        added_by_name: str,
        added_at: str,
        appealability: str,
    ) -> None:
        self._connection.execute(
            f'''
            INSERT INTO {USER_BLACKLIST_TABLE} (
                "Blacklist Scope Guild ID",
                "Unit Guild ID",
                "User ID",
                "Username",
                "User Displayname",
                "Reason",
                "Added By User ID",
                "Added By Name",
                "Date they were added",
                "Blacklist Appealable or Unappealable"
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT("Blacklist Scope Guild ID", "User ID") DO UPDATE SET
                "Unit Guild ID" = excluded."Unit Guild ID",
                "Username" = CASE
                    WHEN excluded."Username" = '' THEN {USER_BLACKLIST_TABLE}."Username"
                    ELSE excluded."Username"
                END,
                "User Displayname" = CASE
                    WHEN excluded."User Displayname" = '' THEN {USER_BLACKLIST_TABLE}."User Displayname"
                    ELSE excluded."User Displayname"
                END,
                "Reason" = excluded."Reason",
                "Added By User ID" = excluded."Added By User ID",
                "Added By Name" = excluded."Added By Name",
                "Date they were added" = excluded."Date they were added",
                "Blacklist Appealable or Unappealable" = excluded."Blacklist Appealable or Unappealable"
            ''',
            (
                scope_guild_id,
                unit_guild_id,
                user_id,
                username,
                user_display_name,
                reason,
                added_by_user_id,
                added_by_name,
                added_at,
                appealability,
            ),
        )

    def _ensure_unit_entry(
        self,
        *,
        scope_guild_id: str,
        unit_guild_id: str,
        added_by_id: str,
        added_by_name: str,
        added_at: str,
        appealability: str,
    ) -> None:
        if not unit_guild_id:
            return
        self._connection.execute(
            '''
            INSERT OR IGNORE INTO "Unit blacklist" (
                "Unit Guild ID",
                "Unit Name",
                "Reason",
                "Added By User ID",
                "Added By Name",
                "Date Added",
                "Appealable or Unappealable"
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ''',
            (
                unit_guild_id,
                unit_guild_id,
                USER_BLACKLIST_AUTO_REASON,
                added_by_id,
                added_by_name,
                added_at,
                appealability,
            ),
        )


class _PrevPageButton(discord.ui.Button["BlacklistListView"]):
    def __init__(self, disabled: bool) -> None:
        super().__init__(
            label="◀ Previous",
            style=discord.ButtonStyle.secondary,
            custom_id="blacklist_prev",
            disabled=disabled,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = cast(BlacklistListView, self.view)
        await view.turn_page(interaction, view.page - 1)


class _NextPageButton(discord.ui.Button["BlacklistListView"]):
    def __init__(self, disabled: bool) -> None:
        super().__init__(
            label="Next ▶",
            style=discord.ButtonStyle.secondary,
            custom_id="blacklist_next",
            disabled=disabled,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = cast(BlacklistListView, self.view)
        await view.turn_page(interaction, view.page + 1)


class BlacklistListView(discord.ui.LayoutView):
    """Paginated v2 LayoutView for browsing user/unit blacklist entries."""

    def __init__(
        self,
        db: BlacklistDatabase,
        guild_id: str,
        entries: list[BlacklistEntry],
        linked_users_by_unit: dict[str, list[UserBlacklistEntry]],
        page: int,
        total: int,
        target_type: str | None,
        page_size: int = PAGE_SIZE,
    ) -> None:
        super().__init__(timeout=180)
        self.db = db
        self.guild_id = guild_id
        self.page = page
        self.total = total
        self.target_type = target_type
        self.page_size = page_size
        self.linked_users_by_unit = linked_users_by_unit
        self._build(entries)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await report_interaction_error(interaction, error, logger=LOGGER, scope="blacklist-list", item=item)

    def _build(self, entries: list[BlacklistEntry]) -> None:
        self.clear_items()
        total_pages = max(1, (self.total + self.page_size - 1) // self.page_size)
        at_first = self.page == 0
        at_last = (self.page + 1) * self.page_size >= self.total

        if not entries:
            content = "*No blacklist entries found.*"
        else:
            lines: list[str] = []
            start_num = self.page * self.page_size + 1
            for index, entry in enumerate(entries):
                reason_suffix = f"\n  ↳ *{entry.reason}*" if entry.reason else ""
                date_str = entry.added_at[:10]
                linked_suffix = ""
                if entry.target_type == "unit":
                    linked_users = self.linked_users_by_unit.get(entry.target_id, [])
                    if linked_users:
                        preview = ", ".join(
                            f"{(user.user_display_name or user.username or user.user_id)} (`{user.user_id}`)"
                            for user in linked_users[:5]
                        )
                        remaining = len(linked_users) - min(len(linked_users), 5)
                        more_suffix = f" + {remaining} more" if remaining > 0 else ""
                        linked_suffix = f"\n  ↳ Linked users ({len(linked_users)}): {preview}{more_suffix}"
                    else:
                        linked_suffix = "\n  ↳ Linked users: none"
                lines.append(
                    f"`{start_num + index}.` **[{entry.target_type.upper()}]** `{entry.target_id}`{reason_suffix}{linked_suffix}\n"
                    f"  ↳ Added by **{entry.added_by_name}** on {date_str}"
                )
            content = "\n\n".join(lines)

        scope = "All Types"
        if self.target_type == "user":
            scope = "Users"
        elif self.target_type == "unit":
            scope = "Units"

        container = cast("discord.ui.Container[Any]", discord.ui.Container(accent_colour=0xC0392B))
        entry_word = "entry" if self.total == 1 else "entries"
        container.add_item(discord.ui.TextDisplay(
            f"# ⛔ Blacklist\n"
            f"**Scope:** {scope} · **Page {self.page + 1} of {total_pages}** · {self.total} {entry_word}\n\n"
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

    async def turn_page(self, interaction: discord.Interaction, new_page: int) -> None:
        entries = await self.db.list_page(
            self.guild_id,
            page=new_page,
            page_size=self.page_size,
            target_type=self.target_type,
        )
        self.linked_users_by_unit = await self.db.list_users_for_units(
            self.guild_id,
            [entry.target_id for entry in entries if entry.target_type == "unit"],
        )
        self.page = new_page
        self._build(entries)
        try:
            await interaction.response.edit_message(view=self)
        except discord.HTTPException:
            pass
