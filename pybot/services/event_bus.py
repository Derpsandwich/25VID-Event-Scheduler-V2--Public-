"""Real-time Discord event bus.

Central publisher/subscriber hub for Discord server events (member join/leave,
role updates, gateway connection state) plus security event processing and
automated moderation triggers. Subscribers are decoupled from the bot's
lifecycle so the core stays clean and modular.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

LOGGER = logging.getLogger("event_scheduler.event_bus")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


# Canonical event names.
EVENT_MEMBER_JOIN = "member.join"
EVENT_MEMBER_LEAVE = "member.leave"
EVENT_MEMBER_UPDATE = "member.update"
EVENT_ROLE_UPDATE = "role.update"
EVENT_MESSAGE = "message"
EVENT_MESSAGE_DELETE = "message.delete"
EVENT_GUILD_JOIN = "guild.join"
EVENT_GUILD_LEAVE = "guild.leave"
EVENT_RECONNECT = "gateway.reconnect"
EVENT_DISCONNECT = "gateway.disconnect"
EVENT_READY = "gateway.ready"
EVENT_LATENCY = "gateway.latency"
EVENT_SECURITY = "security.alert"
EVENT_RATE_LIMIT = "gateway.rate_limit"
EVENT_MODERATION = "moderation.trigger"
EVENT_ON_MEMBER_JOIN = "on.member.join"
EVENT_ON_MEMBER_UPDATE = "on.member.update"
EVENT_ON_MEMBER_REMOVE = "on.member.remove"
EVENT_ON_GUILD_JOIN = "on.guild.join"
EVENT_ON_GUILD_REMOVE = "on.guild.remove"
EVENT_ON_MESSAGE = "on.message"
EVENT_ON_MESSAGE_DELETE = "on.message.delete"
EVENT_ON_VOICE_STATE_UPDATE = "on.voice_state.update"


Subscriber = Callable[..., Awaitable[Any]]


@dataclass(slots=True)
class SecurityEvent:
    """A security-relevant event captured for audit and moderation."""

    kind: str
    guild_id: str
    actor_id: str | None
    target_id: str | None
    severity: str  # info | warning | critical
    summary: str
    metadata: dict[str, Any] = field(default_factory=dict)
    occurred_at: datetime = field(default_factory=utc_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "guild_id": self.guild_id,
            "actor_id": self.actor_id,
            "target_id": self.target_id,
            "severity": self.severity,
            "summary": self.summary,
            "metadata": dict(self.metadata),
            "occurred_at": self.occurred_at.isoformat(),
        }


@dataclass(slots=True)
class ModerationTrigger:
    """A moderation decision produced by the event bus."""

    rule: str
    guild_id: str
    user_id: str
    action: str            # warn | timeout | kick | ban | none
    reason: str
    metadata: dict[str, Any] = field(default_factory=dict)
    triggered_at: datetime = field(default_factory=utc_now)


class RateLimiter:
    """Sliding-window rate limiter for Discord API-sensitive operations."""

    def __init__(self, max_events: int = 10, window_seconds: float = 10.0) -> None:
        self._max = max_events
        self._window = window_seconds
        self._hits: deque[float] = deque()

    def allow(self) -> bool:
        now = time.monotonic()
        while self._hits and now - self._hits[0] > self._window:
            self._hits.popleft()
        if len(self._hits) >= self._max:
            return False
        self._hits.append(now)
        return True

    def remaining(self) -> int:
        now = time.monotonic()
        while self._hits and now - self._hits[0] > self._window:
            self._hits.popleft()
        return max(0, self._max - len(self._hits))


class GatewayMonitor:
    """Live metrics for the Discord gateway connection."""

    def __init__(self) -> None:
        self._latency_samples: deque[float] = deque(maxlen=120)
        self.connected_at: datetime | None = None
        self.last_ready_at: datetime | None = None
        self.total_reconnects = 0
        self.total_disconnects = 0
        self.secure_detections = 0

    def record_latency(self, latency: float | None) -> None:
        if latency is not None and latency >= 0:
            self._latency_samples.append(latency)

    @property
    def average_latency_ms(self) -> float:
        if not self._latency_samples:
            return 0.0
        return (sum(self._latency_samples) / len(self._latency_samples)) * 1000.0

    @property
    def peak_latency_ms(self) -> float:
        return (max(self._latency_samples) * 1000.0) if self._latency_samples else 0.0

    def snapshot(self) -> dict[str, Any]:
        return {
            "connected_at": self.connected_at.isoformat() if self.connected_at else None,
            "last_ready_at": self.last_ready_at.isoformat() if self.last_ready_at else None,
            "total_reconnects": self.total_reconnects,
            "total_disconnects": self.total_disconnects,
            "secure_detections": self.secure_detections,
            "average_latency_ms": round(self.average_latency_ms, 2),
            "peak_latency_ms": round(self.peak_latency_ms, 2),
            "latency_samples": len(self._latency_samples),
        }

    def healthy(self, *, max_latency_ms: float = 2000.0) -> bool:
        if not self.connected_at:
            return False
        return self.average_latency_ms < max_latency_ms


class EventBus:
    """Publish/subscribe hub coupled to Discord gateway semantics."""

    def __init__(self) -> None:
        self._subscribers: dict[str, list[Subscriber]] = defaultdict(list)
        self._limited_events: set[str] = {"message", "member.update"}
        self._limiters: dict[str, RateLimiter] = defaultdict(
            lambda: RateLimiter(max_events=20, window_seconds=10.0)
        )
        self.monitor = GatewayMonitor()
        self.security_log: list[SecurityEvent] = []
        self.moderation_triggers: list[ModerationTrigger] = []
        self._max_security_log = 500

    def subscribe(self, event: str, handler: Subscriber, *, prefixed: bool = False) -> None:
        """Register a handler for an exact event (or a prefixed family)."""
        key = event if prefixed else event
        self._subscribers[key].append(handler)
        LOGGER.debug("Subscribed handler to %s", key)

    async def publish(
        self,
        event: str,
        *args: Any,
        _source: str = "bus",
        **kwargs: Any,
    ) -> None:
        """Dispatch an event to all matching subscribers. Errors never propagate."""
        if event in self._limited_events:
            limiter = self._limiters[event]
            if not limiter.allow():
                LOGGER.debug("Rate limited event %s (remaining=%d)", event, limiter.remaining())
                return

        handlers = list(self._subscribers.get(event, []))
        for handler in handlers:
            try:
                await handler(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001
                LOGGER.error("Event handler for '%s' failed: %s", event, exc)

    # ── Security handling ────────────────────────────────────────────────────
    async def record_security(self, event: SecurityEvent) -> None:
        self.security_log.append(event)
        if len(self.security_log) > self._max_security_log:
            self.security_log.pop(0)
        self.monitor.secure_detections += 1
        await self.publish(EVENT_SECURITY, event)
        if event.severity in ("warning", "critical"):
            await self.publish(EVENT_MODERATION, self._severity_to_trigger(event))
        LOGGER.info(
            "Security event [%s] %s guild=%s actor=%s target=%s",
            event.severity,
            event.kind,
            event.guild_id,
            event.actor_id,
            event.target_id,
        )

    def _severity_to_trigger(self, event: SecurityEvent) -> ModerationTrigger:
        action = "none"
        if event.severity == "critical":
            action = "timeout"
        elif event.severity == "warning":
            action = "warn"
        return ModerationTrigger(
            rule=event.kind,
            guild_id=event.guild_id,
            user_id=event.target_id or "",
            action=action,
            reason=event.summary,
            metadata=event.metadata,
        )

    # ── Gateway monitoring ──────────────────────────────────────────────────
    def gateway_ready(self) -> None:
        now = utc_now()
        self.monitor.connected_at = now
        self.monitor.last_ready_at = now
        LOGGER.info("Gateway ready (connected).")

    def gateway_disconnect(self) -> None:
        self.monitor.total_disconnects += 1
        LOGGER.warning("Gateway disconnected.")

    def gateway_reconnect(self) -> None:
        self.monitor.total_reconnects += 1
        LOGGER.info("Gateway reconnecting.")

    def record_latency(self, latency: float | None) -> None:
        self.monitor.record_latency(latency)
        if self.monitor.healthy():
            asyncio.ensure_future(self.publish(EVENT_LATENCY, latency))

    def recent_security_events(self, *, limit: int = 25) -> list[dict[str, Any]]:
        return [event.to_dict() for event in self.security_log[-limit:]]

    def health_report(self) -> dict[str, Any]:
        return {
            "monitor": self.monitor.snapshot(),
            "security_events_logged": len(self.security_log),
            "moderation_triggers": len(self.moderation_triggers),
        }
