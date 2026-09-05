"""Comprehensive help command for the Event Scheduler bot.

Documents slash commands, explains permission levels, and gives Discord
integration examples — all rendered as ephemeral, discord-safe embeds.
"""

from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands


PERMISSION_LEVELS: tuple[tuple[str, str, str], ...] = (
    (
        "Everyone",
        "All members can use the core scheduler commands: sign up, change your "
        "signup option, withdraw, and check your attendance.",
        "`/event view`, signup buttons, `/stats`",
    ),
    (
        "Event Host",
        "Hosts can create events, save and manage their own templates, and edit "
        "drafts of events they create.",
        "`/event create`, `/event delete` (own), `/template save`",
    ),
    (
        "Event Administrator",
        "Admins can manage any event, delete any event, edit author s(self) and "
        "shared templates, and configure server event defaults.",
        "`/event delete` (any), `/event edit`, `/template overwrite`",
    ),
    (
        "Manage Server",
        "Members holding Discord's Manage Server permission can configure "
        "server-wide settings such as logs, channels, and locale.",
        "`/config set`, `/logs channel`",
    ),
    (
        "Server Owner / Administrator",
        "Full control. Server Owners and Discord Admins can configure role-based "
        "permission systems and manage all server settings.",
        "`/onboarding configure`, `/permissions`",
    ),
)


def _command_rows(tree: discord.app_commands.CommandTree) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    for command in tree.get_commands():
        if isinstance(command, app_commands.Group):
            for sub in command.commands:
                description = getattr(sub, "description", None) or "—"
                rows.append((f"/{command.name} {sub.name}", description))
        else:
            description = getattr(command, "description", None) or "—"
            rows.append((f"/{command.name}", description))
    return sorted(rows)


def _group_commands(rows: list[tuple[str, str]]) -> list[str]:
    sections: list[str] = []
    current_prefix = ""
    current: list[str] = []
    for name, description in rows:
        prefix = name.split(" ")[0]
        if prefix != current_prefix:
            if current:
                sections.append(current_prefix + "\n" + "\n".join(current))
            current_prefix = prefix
            current = []
        current.append(f"`{name}` — {description}")
    if current:
        sections.append(current_prefix + "\n" + "\n".join(current))
    return sections


class HelpCog(commands.Cog):
    """Provides the ``/help`` command for discovering the bot."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @staticmethod
    def _base_embed() -> discord.Embed:
        return discord.Embed(
            title="Event Scheduler — Help",
            description=(
                "The Event Scheduler is an advanced Discord bot for organising "
                "events, tracking attendance, and managing communities. "
                "Use **/help commands** to see every slash command."
            ),
            color=0x5865F2,
        )

    @app_commands.command(name="help", description="Get help with the Event Scheduler bot")
    async def help_command(
        self,
        interaction: discord.Interaction,
        section: str | None = None,
    ) -> None:
        await self._render_help(interaction, section or "")

    @app_commands.command(name="commands", description="List every slash command")
    async def commands_command(self, interaction: discord.Interaction) -> None:
        await self._render_help(interaction, "commands")

    async def _render_help(self, interaction: discord.Interaction, section: str) -> None:
        section = section.strip().lower()
        embed = self._base_embed()

        if section in ("commands", "cmd", "overview"):
            rows = _command_rows(self.bot.tree)
            groups = _group_commands(rows)
            if not groups:
                embed.add_field(name="Commands", value="No slash commands are registered yet.", inline=False)
            for group in groups[:12]:
                lines = group.split("\n")
                name, *body = lines
                value = "\n".join(body) or "—"
                if len(value) > 1024:
                    value = value[:1021] + "..."
                embed.add_field(name=name, value=value, inline=True)
        elif section in ("permissions", "levels", "perms", "roles"):
            embed.description = "Event Scheduler uses layered permission levels for safe moderation."
            for title, body, examples in PERMISSION_LEVELS:
                embed.add_field(
                    name=title,
                    value=f"{body}\n\n*Examples: {examples}*",
                    inline=False,
                )
        elif section in ("integration", "integrations", "examples", "discord"):
            embed.description = "Discord integration examples for the Event Scheduler."
            embed.add_field(
                name="🧭 Event Scheduler",
                value=(
                    "1. Create an event with `/event create`.\n"
                    "2. Members sign up via buttons or a menu.\n"
                    "3. Automatic reminders are sent before the event.\n"
                    "4. A summary is posted after the event closes."
                ),
                inline=False,
            )
            embed.add_field(
                name="📈 Participation Stats",
                value="Use `/stats` to export attendance as a CSV, or view per-member participation.",
                inline=True,
            )
            embed.add_field(
                name="🛡️ Moderation",
                value="Blacklist users with `/blacklist`, and review the audit log channel for actions.",
                inline=True,
            )
        elif section in ("about", "info", "bot"):
            embed.description = (
                "The Event Scheduler is a high-performance event management bot "
                "built with enterprise-grade security, slash command support, "
                "and AI-assisted moderation capabilities."
            )
        else:
            embed.add_field(
                name="Quick start",
                value="Run **/help commands** to list every slash command.",
                inline=False,
            )
            embed.add_field(
                name="Permissions",
                value="Run **/help permissions** to learn about permission levels.",
                inline=False,
            )
            embed.add_field(
                name="Discord integration",
                value="Run **/help integration** to see how the bot fits into your server.",
                inline=False,
            )
            embed.add_field(
                name="About",
                value="Run **/help about** for a short description of the bot.",
                inline=False,
            )

        embed.set_footer(text=f"Requested by {interaction.user.display_name}")
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(HelpCog(bot))
