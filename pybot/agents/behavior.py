"""Member behavior analysis agent.

Tracks recent activity signals per member and produces actionable profiles
without storing any personal data beyond ephemeral counters that age out.
All data is aggregated counts, never raw message content.
"""

from __future__ import annotations

import logging
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone

LOGGER = logging.getLogger("event_scheduler.agents.behavior")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(slots=True)
class MemberBehaviorProfile:
    """Aggregated, ephemeral activity data for a single member."""

    user_id: str
    messages: int = 0
    reactions_given: int = 0
    reactions_received: int = 0
    joins: int = 0
    role_changes: int = 0
    flags: list[str] = field(default_factory=list)

    @property
    def suspicious(self) -> bool:
        return any(flag in self.flags for flag in ("spam_like", "raid_like", "rapid_role_change"))

    def to_dict(self) -> dict[str, object]:
        return {
            "user_id": self.user_id,
            "messages": self.messages,
            "reactions_given": self.reactions_given,
            "reactions_received": self.reactions_received,
            "joins": self.joins,
            "role_changes": self.role_changes,
            "suspicious": self.suspicious,
            "flags": list(self.flags),
        }


class BehaviorAnalyzer:
    """Sliding-window behavior analysis with rate thresholds for spam/raid detection."""

    def __init__(
        self,
        *,
        window_seconds: float = 60.0,
        spam_threshold: int = 15,      # messages in the window
        raid_threshold: int = 8,       # joins in the window
        role_flap_threshold: int = 6,  # role changes in the window
        max_profiles: int = 10_000,
    ) -> None:
        self._window = window_seconds
        self._spam_threshold = spam_threshold
        self._raid_threshold = raid_threshold
        self._role_flap_threshold = role_flap_threshold
        self._events: dict[str, dict[str, list[float]]] = defaultdict(
            lambda: {"message": [], "reaction_give": [], "reaction_recv": [], "join": [], "role": []}
        )
        self._roles_at_join: dict[str, int] = {}
        self._max_profiles = max_profiles

    def _prune(self, user_id: str, key: str) -> None:
        now = time.monotonic()
        bucket = self._events[user_id][key]
        self._events[user_id][key] = [t for t in bucket if now - t <= self._window]

    def _count(self, user_id: str, key: str) -> int:
        self._prune(user_id, key)
        return len(self._events[user_id][key])

    def _bounded(self, user_id: str) -> None:
        if len(self._events) > self._max_profiles:
            oldest = min(self._events, key=lambda uid: sum(map(sum, self._events[uid].values())))
            self._events.pop(oldest, None)

    def record_message(self, user_id: str) -> None:
        self._bounded(user_id)
        self._events[user_id]["message"].append(time.monotonic())

    def record_reaction(self, user_id: str, *, received: bool) -> None:
        key = "reaction_recv" if received else "reaction_give"
        self._events[user_id][key].append(time.monotonic())

    def record_join(self, user_id: str) -> None:
        # Reset role-flap baseline on fresh join.
        self._roles_at_join[user_id] = self._count(user_id, "role")
        self._events[user_id]["join"].append(time.monotonic())

    def record_role_change(self, user_id: str) -> None:
        self._events[user_id]["role"].append(time.monotonic())

    def should_flag_spam(self, user_id: str) -> bool:
        return self._count(user_id, "message") >= self._spam_threshold

    def should_flag_raid(self, user_id: str) -> bool:
        return self._count(user_id, "join") >= self._raid_threshold

    def should_flag_role_flap(self, user_id: str) -> bool:
        return self._count(user_id, "role") >= self._role_flap_threshold

    def profile(self, user_id: str) -> MemberBehaviorProfile:
        profile = MemberBehaviorProfile(
            user_id=user_id,
            messages=self._count(user_id, "message"),
            reactions_given=self._count(user_id, "reaction_give"),
            reactions_received=self._count(user_id, "reaction_recv"),
            joins=self._count(user_id, "join"),
            role_changes=self._count(user_id, "role"),
        )
        if profile.messages >= self._spam_threshold:
            profile.flags.append("spam_like")
        if profile.joins >= self._raid_threshold:
            profile.flags.append("raid_like")
        if profile.role_changes >= self._role_flap_threshold:
            profile.flags.append("rapid_role_change")
        return profile

    def reset(self, user_id: str) -> None:
        self._events.pop(user_id, None)
        self._roles_at_join.pop(user_id, None)
