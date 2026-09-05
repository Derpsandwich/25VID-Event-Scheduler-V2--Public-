from __future__ import annotations

import hashlib
import logging
import time
import traceback
from typing import Any, cast

import discord

from .file_logging import log_error

LOGGER = logging.getLogger("event_scheduler.error_reporting")

# Channel that receives all user-submitted bug reports (BUG_REPORT_CHANNEL_ID).
_USER_ERROR_MESSAGE = (
    "An error occurred and has been logged for review. "
    "If this keeps happening, please report this to my Developers."
)

# Rate-limit: skip channel send if same bug_code was sent within this window.
_RATE_LIMIT_SECONDS = 60
_recent_reports: dict[str, float] = {}


def _unwrap_error(error: Exception) -> Exception:
    original = getattr(error, "original", None)
    if isinstance(original, Exception):
        return original
    return error


def _trace_site(error: Exception) -> tuple[str, int, str]:
    tb = error.__traceback__
    if tb is None:
        return ("unknown", 0, "unknown")
    extracted = traceback.extract_tb(tb)
    if not extracted:
        return ("unknown", 0, "unknown")
    last = extracted[-1]
    file_name = last.filename.replace("\\", "/").split("/")[-1]
    line_no = int(last.lineno) if last.lineno is not None else 0
    func_name = last.name or "unknown"
    return (file_name, line_no, func_name)


def build_bug_report_code(
    error: Exception,
    *,
    scope: str,
    item: discord.ui.Item[Any] | None = None,
) -> str:
    root = _unwrap_error(error)
    file_name, line_no, func_name = _trace_site(root)
    item_name = type(item).__name__ if item is not None else "none"
    item_custom_id = str(getattr(item, "custom_id", "") or "") if item is not None else ""
    signature = "|".join(
        [
            scope,
            type(root).__name__,
            root.__class__.__module__,
            str(root).strip(),
            file_name,
            str(line_no),
            func_name,
            item_name,
            item_custom_id,
        ]
    )
    digest = hashlib.sha1(signature.encode("utf-8")).hexdigest()[:10].upper()
    return f"BUG-{digest}"


async def _send_ephemeral(interaction: discord.Interaction, content: str) -> None:
    try:
        if interaction.response.is_done():
            await interaction.followup.send(content, ephemeral=True)
        else:
            await interaction.response.send_message(content, ephemeral=True)
    except Exception:
        pass


async def _send_report_to_channel(
    client: discord.Client,
    *,
    bug_code: str,
    scope: str,
    error_type: str,
    error_detail: str,
    user_id: str,
    username: str,
    display_name: str,
    guild_id: str | None = None,
    guild_name: str | None = None,
) -> None:
    """Send an automatic error report to the bug report channel."""
    now = time.monotonic()
    last_sent = _recent_reports.get(bug_code)
    if last_sent is not None and (now - last_sent) < _RATE_LIMIT_SECONDS:
        LOGGER.debug("Skipping duplicate channel report for %s (rate-limited)", bug_code)
        return
    _recent_reports[bug_code] = now
    stale = [k for k, v in _recent_reports.items() if (now - v) > _RATE_LIMIT_SECONDS * 2]
    for k in stale:
        _recent_reports.pop(k, None)

    ping_ms = round(client.latency * 1000)
    guild_line = ""
    if guild_id:
        guild_line = f"\n**Guild:** {guild_name or 'Unknown'} (`{guild_id}`)"

    report_view = discord.ui.LayoutView(timeout=None)
    container = cast(discord.ui.Container[Any], discord.ui.Container(accent_colour=0xE74C3C))
    container.add_item(discord.ui.TextDisplay(f"## Auto Error Report — `{bug_code}`"))
    container.add_item(discord.ui.Separator())
    container.add_item(discord.ui.TextDisplay(
        f"**User:** {display_name} (`{username}`) — <@{user_id}>\n"
        f"**Command:** `/{scope}`\n"
        f"**Bot Ping:** {ping_ms}ms"
        f"{guild_line}"
    ))
    container.add_item(discord.ui.Separator())
    container.add_item(discord.ui.TextDisplay(
        f"**Error Type:** `{error_type}`\n"
        f"**Error Detail:**\n```\n{error_detail[:800]}\n```"
    ))
    report_view.add_item(container)
    from .config import SETTINGS

    channel_id = SETTINGS.bug_report_channel_id
    if not channel_id:
        return
    try:
        ch = client.get_channel(channel_id)
        if not isinstance(ch, discord.TextChannel):
            ch = await client.fetch_channel(channel_id)  # type: ignore[assignment]
        if isinstance(ch, discord.TextChannel):
            await ch.send(view=cast(Any, report_view))
    except Exception as exc:
        LOGGER.warning("Failed to send auto error report to channel: %s", exc)


async def report_command_error(
    interaction: discord.Interaction,
    error: Exception,
    *,
    logger: logging.Logger,
    scope: str,
) -> str:
    """Report a code error from a slash command handler.

    Generates a bug code, logs it to console, sends an automatic report
    to the bug report channel, and returns the code string for internal use.
    The bug code is NOT shown to the user.
    """
    root = _unwrap_error(error)
    bug_code = build_bug_report_code(root, scope=scope)
    user_id = str(getattr(interaction.user, "id", "unknown"))
    username = str(getattr(interaction.user, "name", "unknown"))
    display_name = str(getattr(interaction.user, "display_name", username))
    error_type = type(root).__name__
    error_detail = str(root).strip() or "(no detail)"
    guild_id = str(interaction.guild_id) if interaction.guild_id else None
    guild_name = interaction.guild.name if interaction.guild else None

    logger.error(
        "Command error [%s] scope=%s user=%s: %s",
        bug_code,
        scope,
        user_id,
        root,
        exc_info=root,
    )

    tb_str = "".join(traceback.format_exception(type(root), root, root.__traceback__))
    log_error(
        bug_code=bug_code,
        scope=scope,
        error_type=error_type,
        error_detail=error_detail,
        user_id=user_id,
        username=username,
        display_name=display_name,
        traceback_str=tb_str,
    )

    await _send_report_to_channel(
        interaction.client,
        bug_code=bug_code,
        scope=scope,
        error_type=error_type,
        error_detail=error_detail,
        user_id=user_id,
        username=username,
        display_name=display_name,
        guild_id=guild_id,
        guild_name=guild_name,
    )
    return bug_code


async def report_interaction_error(
    interaction: discord.Interaction,
    error: Exception,
    *,
    logger: logging.Logger,
    scope: str,
    item: discord.ui.Item[Any] | None = None,
) -> str:
    root = _unwrap_error(error)
    bug_code = build_bug_report_code(root, scope=scope, item=item)
    item_name = type(item).__name__ if item is not None else "none"
    user_id = str(getattr(interaction.user, "id", "unknown"))

    logger.error(
        "Interaction error [%s] scope=%s item=%s user=%s: %s",
        bug_code,
        scope,
        item_name,
        user_id,
        root,
        exc_info=root,
    )

    tb_str = "".join(traceback.format_exception(type(root), root, root.__traceback__))
    username = str(getattr(interaction.user, "name", "unknown"))
    display_name = str(getattr(interaction.user, "display_name", username))
    guild_id = str(interaction.guild_id) if interaction.guild_id else None
    guild_name = interaction.guild.name if interaction.guild else None
    log_error(
        bug_code=bug_code,
        scope=scope,
        error_type=type(root).__name__,
        error_detail=str(root).strip() or "(no detail)",
        user_id=user_id,
        username=username,
        display_name=display_name,
        traceback_str=tb_str,
        extra={"item_name": item_name},
    )

    error_type = type(root).__name__
    error_detail = str(root).strip() or "(no detail)"

    await _send_report_to_channel(
        interaction.client,
        bug_code=bug_code,
        scope=scope,
        error_type=error_type,
        error_detail=error_detail,
        user_id=user_id,
        username=username,
        display_name=display_name,
        guild_id=guild_id,
        guild_name=guild_name,
    )

    await _send_ephemeral(interaction, _USER_ERROR_MESSAGE)
    return bug_code
