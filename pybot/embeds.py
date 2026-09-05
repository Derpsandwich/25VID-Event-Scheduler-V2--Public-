from __future__ import annotations

from io import StringIO
import csv
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, cast

import discord

from .constants import EMBED_COLORS, STATUS_CLOSED, STATUS_COMPLETED


def _status_text(status: str) -> str:
    return status.replace("_", " ").title()


def build_event_embed(event: Mapping[str, Any]) -> discord.Embed:
    event_date = cast(datetime | None, event.get("event_date"))
    close_at = cast(datetime | None, event.get("close_at"))
    color = EMBED_COLORS.get(event["status"], EMBED_COLORS["OPEN"] if "OPEN" in EMBED_COLORS else 0x2ECC71)
    embed = discord.Embed(title=event["title"], description=event["description"] or "No description provided.", color=color)
    if event["image_url"]:
        embed.set_image(url=event["image_url"])
    if event_date:
        embed.add_field(name="Starts", value=discord.utils.format_dt(event_date, style="F"), inline=False)
        embed.add_field(name="Relative", value=discord.utils.format_dt(event_date, style="R"), inline=True)
    embed.add_field(name="Status", value=_status_text(event["status"]), inline=True)
    if event["duration"]:
        embed.add_field(name="Duration", value=f"{event['duration']} min", inline=True)
    if close_at:
        embed.add_field(name="Closes", value=discord.utils.format_dt(close_at, style="R"), inline=True)
    if event["max_participants"]:
        active_count = sum(1 for participant in event["participants"] if not participant["is_waitlisted"])
        embed.add_field(name="Capacity", value=f"{active_count}/{event['max_participants']}", inline=True)
    if event["allowed_role_id"]:
        embed.add_field(name="Signup Role", value=f"<@&{event['allowed_role_id']}>", inline=True)

    template_options = cast(list[Mapping[str, Any]], event["template"]["options"] if event["template"] else [])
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
        lines: list[str] = []
        if joined:
            lines.append("\n".join(f"• {name}" for name in joined))
        if waitlisted:
            lines.append("Waitlist:\n" + "\n".join(f"• {name}" for name in waitlisted))
        slot_suffix = ""
        if option["max_slots"] is not None:
            slot_suffix = f" ({len(joined)}/{option['max_slots']})"
        embed.add_field(
            name=f"{option['emoji']} {option['label']}{slot_suffix}",
            value="\n\n".join(lines) if lines else "No one yet.",
            inline=False,
        )
    footer = f"Event ID: {event['id']}"
    if event["status"] in {STATUS_CLOSED, STATUS_COMPLETED}:
        footer += " • Registrations are closed"
    embed.set_footer(text=footer)
    return embed


def build_summary_embed(event: Mapping[str, Any]) -> discord.Embed:
    event_date = cast(datetime, event["event_date"])
    embed = discord.Embed(
        title=f"Summary: {event['title']}",
        description=f"Event finished at {discord.utils.format_dt(event_date, style='F')}",
        color=EMBED_COLORS[STATUS_COMPLETED],
    )
    grouped: dict[str, list[str]] = {}
    for participant in event["participants"]:
        if participant["is_waitlisted"]:
            continue
        grouped.setdefault(participant["option_label"], []).append(participant["user_name"])
    for label, names in grouped.items():
        embed.add_field(name=label, value="\n".join(f"• {name}" for name in names), inline=False)
    if not grouped:
        embed.description = "No confirmed participants."
    return embed


def build_reminder_embed(event: Mapping[str, Any], minutes_before: int) -> discord.Embed:
    event_date = cast(datetime, event["event_date"])
    embed = discord.Embed(
        title=f"Reminder: {event['title']}",
        description=(
            f"This event starts {minutes_before} minute(s) from now.\n"
            f"Start time: {discord.utils.format_dt(event_date, style='F')}"
        ),
        color=EMBED_COLORS.get(event["status"], 0x2ECC71),
    )
    active_count = sum(1 for participant in event["participants"] if not participant["is_waitlisted"])
    embed.add_field(name="Confirmed Participants", value=str(active_count), inline=True)
    return embed


def build_stats_embed(guild_name: str, stats: Sequence[Mapping[str, Any]]) -> discord.Embed:
    embed = discord.Embed(title=f"Statistics for {guild_name}", color=0x3498DB)
    if not stats:
        embed.description = "No participation data has been recorded yet."
        return embed
    lines: list[str] = []
    for index, row in enumerate(stats, start=1):
        lines.append(
            f"{index}. {row['user_name']} — attended {row['attended']}, maybe {row['maybe']}, declined {row['declined']}"
        )
    embed.description = "\n".join(lines)
    return embed


def build_stats_csv(stats: Sequence[Mapping[str, Any]]) -> bytes:
    output = StringIO()
    writer = csv.writer(output)
    writer.writerow(["user_id", "user_name", "attended", "maybe", "declined", "no_show"])
    for row in stats:
        writer.writerow([
            row["user_id"],
            row["user_name"],
            row["attended"],
            row["maybe"],
            row["declined"],
            row["no_show"],
        ])
    return output.getvalue().encode("utf-8")
