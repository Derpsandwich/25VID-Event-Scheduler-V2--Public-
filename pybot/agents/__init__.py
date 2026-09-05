"""AI-powered moderation, member behavior analysis, server health monitoring,
and customizable response templates for the Event Scheduler Discord bot.

These "agents" run as stateless policy engines (no external LLM or cloud
dependencies). They combine heuristics, rule sets, and locally tunable
thresholds so they deploy safely and remain fully Discord ToS compliant.
"""

from __future__ import annotations

from .behavior import BehaviorAnalyzer, MemberBehaviorProfile
from .health import ServerHealthMonitor, HealthReport
from .moderation import DiscordAIRules, ModeratorAgent, ModerationDecision
from .templates import ResponseTemplates

__all__ = [
    "BehaviorAnalyzer",
    "MemberBehaviorProfile",
    "ServerHealthMonitor",
    "HealthReport",
    "DiscordAIRules",
    "ModeratorAgent",
    "ModerationDecision",
    "ResponseTemplates",
]
