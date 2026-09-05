"""Automated moderation agent.

Applies a configurable rule set (DiscordAIRules) to messages and behavior
signals to produce safe, reversible moderation decisions. Defaults favour
warnings and timeouts over deletions/bans so actions stay auditable and
non-destructive by design.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

LOGGER = logging.getLogger("event_scheduler.agents.moderation")


@dataclass(slots=True)
class DiscordAIRules:
    """Tunable thresholds and keyword filters for the moderation agent."""

    enable_spam_protection: bool = True
    enable_link_filtering: bool = True
    enable_profanity_filtering: bool = True
    enable_url_phishing_heuristics: bool = True

    # Allow-listed safe domains (never flagged).
    allowed_domains: frozenset[str] = frozenset({
        "discord.com", "discordapp.com", "github.com", "youtube.com",
        "youtu.be", "twitch.tv", "x.com", "twitter.com",
    })
    # Keywords considered coarse language. Deliberately minimal to avoid false
    # positives in gaming/military (e.g. "raid", "flood"). Extend per-server
    # via ``DiscordAIRules.with_patterns(extra_profanity=...)``.
    profanity_terms: frozenset[str] = frozenset({"spam"})

    max_message_length: int = 2000
    max_mentions_per_message: int = 10
    max_invite_links: int = 3

    @classmethod
    def with_patterns(
        cls,
        *,
        extra_profanity: set[str] | None = None,
        extra_allowed_domains: set[str] | None = None,
    ) -> "DiscordAIRules":
        rules = cls()
        if extra_profanity:
            rules.profanity_terms = frozenset(rules.profanity_terms) | frozenset(extra_profanity)
        if extra_allowed_domains:
            rules.allowed_domains = frozenset(rules.allowed_domains) | frozenset(extra_allowed_domains)
        return rules


@dataclass(slots=True)
class ModerationDecision:
    action: str            # none | warn | delete | timeout
    reason: str
    severity: str          # info | warning | critical
    matched: str | None = None
    confidence: float = 0.0

    @property
    def is_actionable(self) -> bool:
        return self.action != "none"


_URL_RE = re.compile(r"(?:https?://|www\.)[^\s]+", re.IGNORECASE)
_INVITE_RE = re.compile(r"discord\.(?:gg|com/invite)/[A-Za-z0-9_-]+", re.IGNORECASE)
_MENTION_RE = re.compile(r"<@[!&]?\d+>")


class ModeratorAgent:
    """Deterministic, rule-based moderation. AI-pluggable but dependency-free."""

    def __init__(self, rules: DiscordAIRules | None = None) -> None:
        self._rules = rules or DiscordAIRules()

    def evaluate_defaults(self) -> DiscordAIRules:
        return self._rules

    def analyze_message(self, content: str, *, ignore_bots: bool = True) -> ModerationDecision:
        """
        Analyze a single message's text against the rule set. Returns the
        highest-severity decision found (never performs the action itself).
        """
        decisions: list[ModerationDecision] = []

        if self._rules.enable_link_filtering and _URL_RE.search(content):
            urls = _URL_RE.findall(content)
            suspicious = [u for u in urls if not self._is_allowed(u)]
            if suspicious:
                decisions.append(
                    ModerationDecision(
                        action="delete",
                        reason="Suspicious or blocked link posted.",
                        severity="warning",
                        matched=suspicious[0][:120],
                        confidence=0.7,
                    )
                )

        if self._rules.enable_link_filtering:
            invites = _INVITE_RE.findall(content)
            if len(invites) > self._rules.max_invite_links:
                decisions.append(
                    ModerationDecision(
                        action="delete",
                        reason="Too many Discord invite links.",
                        severity="warning",
                        matched=str(len(invites)),
                        confidence=0.8,
                    )
                )

        mentions = _MENTION_RE.findall(content)
        if len(mentions) > self._rules.max_mentions_per_message:
            decisions.append(
                ModerationDecision(
                    action="timeout",
                    reason="Excessive mention spam (potential pinging abuse).",
                    severity="warning",
                    matched=str(len(mentions)),
                    confidence=0.75,
                )
            )

        if self._rules.enable_profanity_filtering:
            lower = content.lower()
            for term in self._rules.profanity_terms:
                if term in lower:
                    decisions.append(
                        ModerationDecision(
                            action="warn",
                            reason=f"Coarse language detected ('{term}').",
                            severity="info",
                            matched=term,
                            confidence=0.6,
                        )
                    )

        if self._rules.enable_url_phishing_heuristics and _URL_RE.search(content):
            for url in _URL_RE.findall(content):
                if self._looks_phishy(url):
                    decisions.append(
                        ModerationDecision(
                            action="delete",
                            reason="URL resembles a phishing pattern.",
                            severity="critical",
                            matched=url[:120],
                            confidence=0.85,
                        )
                    )
                    break

        if not decisions:
            return ModerationDecision(action="none", reason="Message is clean.", severity="info")

        # Rank: critical > timeout > delete > warn.
        rank = {"critical": 3, "timeout": 2, "delete": 1, "warn": 0}
        return max(decisions, key=lambda d: (rank.get(d.severity, -1), rank.get(d.action, -1)))

    def _is_allowed(self, url: str) -> bool:
        for domain in self._rules.allowed_domains:
            if domain in url:
                return True
        return False

    @staticmethod
    def _looks_phishy(url: str) -> bool:
        lowered = url.lower()
        indicators = ("discord.com" in lowered and "@" in lowered, "free-nitro" in lowered, "gift" in lowered)
        return any(indicators)

    def handle_behavior(self, profile: object) -> ModerationDecision:
        """Translate a MemberBehaviorProfile's flags into a decision."""
        flags = list(getattr(profile, "flags", None) or [])
        if not flags or not getattr(profile, "suspicious", False):
            return ModerationDecision(action="none", reason="Behavior within normal bounds.", severity="info")
        if "raid_like" in flags:
            return ModerationDecision(
                action="timeout",
                reason="Possible raid behavior detected (rapid joins).",
                severity="warning",
                confidence=0.8,
            )
        if "spam_like" in flags:
            return ModerationDecision(
                action="timeout",
                reason="Message flooding detected from this member.",
                severity="warning",
                confidence=0.75,
            )
        if "rapid_role_change" in flags:
            return ModerationDecision(
                action="warn",
                reason="Rapid role changes may indicate privilege escalation attempts.",
                severity="warning",
                confidence=0.6,
            )
        return ModerationDecision(action="none", reason="Behavior within normal bounds.", severity="info")
