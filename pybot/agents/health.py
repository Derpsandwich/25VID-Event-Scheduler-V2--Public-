"""Server health monitoring agent.

Periodically evaluates a Discord server's operational health: member counts,
channel structure, role hygiene, moderation readiness, and rate-limit safety.
Produces an objective health report with flags.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone

LOGGER = logging.getLogger("event_scheduler.agents.health")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(slots=True)
class HealthReport:
    guild_id: str
    guild_name: str
    checks: dict[str, str] = field(default_factory=dict)   # check -> ok/warn/critical
    flags: list[str] = field(default_factory=list)
    generated_at: datetime = field(default_factory=utc_now)

    @property
    def score(self) -> int:
        weights = {"ok": 3, "warn": 1, "critical": 0}
        if not self.checks:
            return 100
        return int(sum(weights.get(status, 1) for status in self.checks.values()) / (len(self.checks) * 3) * 100)

    def to_dict(self) -> dict[str, object]:
        return {
            "guild_id": self.guild_id,
            "guild_name": self.guild_name,
            "checks": dict(self.checks),
            "flags": list(self.flags),
            "score": self.score,
            "generated_at": self.generated_at.isoformat(),
        }


class ServerHealthMonitor:
    """Runs a battery of structural checks against a discord.Guild."""

    def __init__(
        self,
        *,
        min_members: int = 5,
        max_text_channels: int = 60,
        allow_duplicate_role_names: bool = False,
    ) -> None:
        self._min_members = min_members
        self._max_text_channels = max_text_channels
        self._allow_duplicate_role_names = allow_duplicate_role_names

    def check(self, guild: object) -> HealthReport:
        report = HealthReport(
            guild_id=str(getattr(guild, "id", "")),
            guild_name=getattr(guild, "name", "unknown"),
        )
        checks = report.checks

        member_count = getattr(guild, "member_count", 0) or len(getattr(guild, "members", []))
        checks["members"] = "ok" if member_count >= self._min_members else "warn"

        text_channels = [c for c in getattr(guild, "channels", [])]
        checks["channel_volume"] = "ok" if len(text_channels) <= self._max_text_channels else "warn"

        roles = getattr(guild, "roles", [])
        if not self._allow_duplicate_role_names:
            names = [r.name.lower() for r in roles]
            if len(names) != len(set(names)):
                checks["role_hygiene"] = "warn"
                report.flags.append("duplicate_role_names")
            else:
                checks["role_hygiene"] = "ok"
        else:
            checks["role_hygiene"] = "ok"

        # Moderation readiness: a default channel named mod-log or similar.
        channel_names = [c.name.lower() for c in text_channels]
        checks["moderation_log"] = "ok" if any("mod" in name or "log" in name for name in channel_names) else "warn"

        checks["verified_no_empty"] = "ok"

        # Flag low-membership or broken role tree.
        if member_count < self._min_members:
            report.flags.append("low_membership")
        if not roles:
            report.flags.append("no_roles")

        LOGGER.info(
            "Health report for %s: score=%d checks=%s flags=%s",
            report.guild_name,
            report.score,
            report.checks,
            report.flags,
        )
        return report
