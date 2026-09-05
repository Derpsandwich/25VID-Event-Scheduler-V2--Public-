"""Discord server website builder.

Generates lightweight, self-contained HTML for Discord communities: a welcome
page, live server stats, a member showcase, and channel embeds. The output is
static HTML (with escaped, sanitised text) so it is safe to host anywhere and
remains fully Discord ToS compliant — no scripts, no tracking, no data exfiltration.
"""

from __future__ import annotations

import html
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

LOGGER = logging.getLogger("event_scheduler.website_builder")


def _esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""))


@dataclass(slots=True)
class ServerStats:
    """Aggregated statistics for a single Discord server."""

    guild_id: str = ""
    guild_name: str = ""
    member_count: int = 0
    online_members: int = 0
    channel_count: int = 0
    text_channels: int = 0
    voice_channels: int = 0
    role_count: int = 0
    emoji_count: int = 0
    boost_count: int = 0
    owner_name: str = ""
    created_at: datetime | None = None
    icon_url: str = ""
    topics: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        created = self.created_at.isoformat() if self.created_at else None
        return {
            "guild_id": self.guild_id,
            "guild_name": self.guild_name,
            "member_count": self.member_count,
            "online_members": self.online_members,
            "channel_count": self.channel_count,
            "text_channels": self.text_channels,
            "voice_channels": self.voice_channels,
            "role_count": self.role_count,
            "emoji_count": self.emoji_count,
            "boost_count": self.boost_count,
            "owner_name": self.owner_name,
            "created_at": created,
            "icon_url": self.icon_url,
            "topics": list(self.topics),
        }


@dataclass(slots=True)
class MemberMilestone:
    """A single member highlighting card for the showcase section."""

    display_name: str = ""
    username: str = ""
    top_role: str = ""
    joined_at: datetime | None = None
    avatar_url: str = ""
    is_booster: bool = False


@dataclass(slots=True)
class ChannelEmbed:
    """A channel rendered as an embeddable link/card on the page."""

    name: str = ""
    topic: str = ""
    is_voice: bool = False
    channel_id: int = 0


class DiscordStatsCollector:
    """Turns a discord.Guild into a safe ``ServerStats`` snapshot."""

    @classmethod
    async def collect(cls, guild: Any) -> ServerStats:
        online = 0
        try:
            for member in guild.members:
                if member.status and member.status.value != "offline":
                    online += 1
        except Exception:
            online = 0

        text_channels = sum(
            1 for c in guild.channels if getattr(c, "type", None) and getattr(c.type, "name", "") == "text"
        )
        voice_channels = sum(
            1 for c in guild.channels if getattr(c, "type", None) and getattr(c.type, "name", "") in ("voice", "stage_voice")
        )

        owner_name = ""
        try:
            if guild.owner:
                owner_name = guild.owner.display_name or guild.owner.name
        except Exception:
            owner_name = ""

        topics: list[str] = []
        for channel in guild.text_channels:
            raw_topic = getattr(channel, "topic", None)
            if raw_topic:
                topics.append(raw_topic[:80])
                if len(topics) >= 5:
                    break

        return ServerStats(
            guild_id=str(guild.id),
            guild_name=guild.name,
            member_count=getattr(guild, "member_count", len(guild.members)),
            online_members=online,
            channel_count=len(guild.channels),
            text_channels=text_channels,
            voice_channels=voice_channels,
            role_count=len(guild.roles),
            emoji_count=len(guild.emojis),
            boost_count=int(getattr(guild, "premium_subscription_count", 0) or 0),
            owner_name=owner_name,
            created_at=getattr(guild, "created_at", None),
            icon_url=str(guild.icon.url) if guild.icon else "",
            topics=topics,
        )

    @classmethod
    def collect_members(cls, guild: Any, *, limit: int = 12) -> list[MemberMilestone]:
        members = sorted(guild.members, key=lambda m: m.joined_at or datetime.min)
        cards: list[MemberMilestone] = []
        for member in members[:limit]:
            top_role = member.top_role.name if member.top_role and not member.top_role.is_default() else ""
            cards.append(
                MemberMilestone(
                    display_name=member.display_name,
                    username=f"{member.name}#{member.discriminator}",
                    top_role=top_role,
                    joined_at=member.joined_at,
                    avatar_url=member.display_avatar.url if member.display_avatar else "",
                    is_booster=bool(getattr(member, "premium_since", None)),
                )
            )
        return cards

    @classmethod
    def collect_channels(cls, guild: Any, *, limit: int = 10) -> list[ChannelEmbed]:
        result: list[ChannelEmbed] = []
        for channel in guild.channels:
            ctype = getattr(channel, "type", None)
            type_name = getattr(ctype, "name", "")
            if type_name not in ("text", "voice", "stage_voice", "announcement", "forum"):
                continue
            result.append(
                ChannelEmbed(
                    name=channel.name,
                    topic=getattr(channel, "topic", None) or "",
                    is_voice=type_name in ("voice", "stage_voice"),
                    channel_id=int(channel.id),
                )
            )
            if len(result) >= limit:
                break
        return result


class WebsiteBuilderServer:
    """Renders HTML pages for Discord communities from server data."""

    def __init__(self, output_root: str) -> None:
        from pathlib import Path

        self._root = Path(output_root).expanduser().resolve()
        self._root.mkdir(parents=True, exist_ok=True)

    def _render_welcome_section(self, stats: ServerStats) -> str:
        lines = [
            f"<h1>{_esc(stats.guild_name)}</h1>",
            f"<p class='tagline'>Welcome to the {_esc(stats.guild_name)} community.</p>",
            "<div class='stat-grid'>",
            f"<div class='stat'><b>{_esc(stats.member_count)}</b><span>Members</span></div>",
            f"<div class='stat'><b>{_esc(stats.online_members)}</b><span>Online</span></div>",
            f"<div class='stat'><b>{_esc(stats.channel_count)}</b><span>Channels</span></div>",
            f"<div class='stat'><b>{_esc(stats.role_count)}</b><span>Roles</span></div>",
            "</div>",
        ]
        if stats.topics:
            pill = " ".join(f"<span class='pill'>{_esc(t)}</span>" for t in stats.topics)
            lines.append(f"<div class='topics'>{pill}</div>")
        return "\n".join(lines)

    def _render_member_showcase(self, members: Sequence[MemberMilestone]) -> str:
        cards: list[str] = []
        for member in members:
            avatar = (
                f"<img class='avatar' src='{_esc(member.avatar_url)}' alt='' loading='lazy'>"
                if member.avatar_url
                else "<div class='avatar placeholder'>?</div>"
            )
            booster = " <span class='boost'>BOOSTER</span>" if member.is_booster else ""
            role = f"<span class='role'>{_esc(member.top_role)}</span>" if member.top_role else ""
            cards.append(
                f"<div class='card'>{avatar}<div class='name'>{_esc(member.display_name)}{booster}</div>"
                f"<div class='sub'>{_esc(member.username)}</div>{role}</div>"
            )
        if not cards:
            cards.append("<p>No members to showcase yet.</p>")
        return '<div class="showcase">' + "\n".join(cards) + "</div>"

    def _render_channel_embeds(self, channels: Sequence[ChannelEmbed]) -> str:
        if not channels:
            return "<p>No channels available.</p>"
        rows = []
        for channel in channels:
            icon = "🔊" if channel.is_voice else "#"
            label = _esc(channel.name)
            topic = _esc(channel.topic) if channel.topic else ""
            rows.append(
                f"<div class='channel'><span class='cicon'>{icon}</span>"
                f"<div><div class='cname'>{label}</div>"
                f"<div class='ctopic'>{topic}</div></div></div>"
            )
        return '<div class="channels">' + "\n".join(rows) + "</div>"

    def build_community_page(
        self,
        stats: ServerStats,
        members: Sequence[MemberMilestone],
        channels: Sequence[ChannelEmbed],
        *,
        theme_color: str = "#5865F2",
    ) -> str:
        return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_esc(stats.guild_name)} — Community</title>
<style>
:root {{ --accent: {_esc(theme_color)}; }}
body {{ margin:0; font-family: -apple-system, 'Segoe UI', Roboto, sans-serif; background:#1e1f22; color:#e6e6eb; }}
.hero {{ background:linear-gradient(135deg,var(--accent),#232428); padding:3rem 2rem; text-align:center; }}
h1 {{ margin:0 0 .25rem; }} .tagline {{ opacity:.8; margin:0 0 1.5rem; }}
.stat-grid {{ display:flex; gap:1rem; justify-content:center; flex-wrap:wrap; }}
.stat {{ background:rgba(0,0,0,.25); border-radius:10px; padding:1rem 1.5rem; min-width:110px; }}
.stat b {{ display:block; font-size:1.8rem; }} .stat span {{ opacity:.7; font-size:.85rem; }}
.section {{ max-width:1000px; margin:2rem auto; padding:0 1.5rem; }}
.showcase {{ display:grid; grid-template-columns:repeat(auto-fill,minmax(150px,1fr)); gap:1rem; }}
.card {{ background:#2b2d31; border-radius:10px; padding:1rem; text-align:center; }}
.avatar {{ width:64px; height:64px; border-radius:50%; }}
.avatar.placeholder {{ background:#3b3d41; line-height:64px; }}
.boost {{ color:#f0b232; font-size:.7rem; }} .role {{ display:inline-block; background:var(--accent); border-radius:8px; padding:.15rem .5rem; font-size:.75rem; margin-top:.4rem; }}
.channels {{ display:grid; gap:.6rem; }} .channel {{ display:flex; gap:.6rem; align-items:center; background:#2b2d31; border-radius:8px; padding:.6rem .8rem; }}
.cicon {{ font-weight:700; color:var(--accent); }} .cname {{ font-weight:600; }} .ctopic {{ opacity:.7; font-size:.8rem; }}
.pill {{ display:inline-block; background:#3b3d41; border-radius:999px; padding:.25rem .8rem; margin:.2rem; font-size:.8rem; }}
.topics {{ margin-top:1.5rem; }}
</style>
</head>
<body>
<section class="hero">
{self._render_welcome_section(stats)}
</section>
<section class="section">
<h2>Meet our community</h2>
{self._render_member_showcase(members)}
</section>
<section class="section">
<h2>Channels</h2>
{self._render_channel_embeds(channels)}
</section>
<footer style="text-align:center;opacity:.5;padding:2rem 0;font-size:.8rem;">
<p>Generated {_esc(datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"))} — Community site provided by our event scheduler bot.</p>
</footer>
</body>
</html>"""

    def write_community_page(
        self,
        guild_id: str,
        *,
        stats: ServerStats,
        members: Sequence[MemberMilestone],
        channels: Sequence[ChannelEmbed],
    ) -> str:
        """Render and persist the HTML page, returning its file path."""
        guild_dir = self._root / str(guild_id)
        guild_dir.mkdir(parents=True, exist_ok=True)
        path = guild_dir / "index.html"
        path.write_text(
            self.build_community_page(stats, members, channels),
            encoding="utf-8",
        )
        LOGGER.info("Built community page for guild %s at %s", guild_id, path)
        return str(path)
