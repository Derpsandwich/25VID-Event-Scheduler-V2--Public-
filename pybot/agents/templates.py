"""Customizable response templates.

Simple, safe template engine for per-guild messages: welcome messages, role
assignment notices, and moderation notifications. Templates support a small
variable subset ({{mention}}, {{name}}, {{server}}) and strings are never
evaluated as code.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

LOGGER = logging.getLogger("event_scheduler.agents.templates")


class RenderError(ValueError):
    """Raised when a template cannot be rendered safely."""


DEFAULT_WELCOME_TEMPLATE: str = (
    "Welcome to **{{server}}**, {{mention}}! Please read the rules and verify "
    "your account to get full access."
)
DEFAULT_ROLE_TEMPLATE: str = "{{mention}}, your role was updated to **{{role}}**."
DEFAULT_WARNING_TEMPLATE: str = "{{mention}}, please mind the server rules."


class ResponseTemplates:
    """Token-substitution template store with per-guild customisation."""

    VARIABLES = frozenset({"mention", "name", "server", "role", "count"})

    def __init__(self) -> None:
        self._templates: dict[tuple[str, str], str] = {}
        self._welcome = DEFAULT_WELCOME_TEMPLATE
        self._role = DEFAULT_ROLE_TEMPLATE
        self._warning = DEFAULT_WARNING_TEMPLATE

    def set_welcome(self, template: str) -> None:
        style = self.validate(template)
        self._welcome = template
        self._templates[("welcome", "*")] = template
        LOGGER.debug("Welcome template updated.")

    def set_role(self, template: str) -> None:
        self.validate(template)
        self._role = template

    def set_warning(self, template: str) -> None:
        self.validate(template)
        self._warning = template

    def set_guild_template(self, guild_id: str, kind: str, template: str) -> None:
        self.validate(template)
        self._templates[(kind, guild_id)] = template

    def get_guild_template(self, guild_id: str, kind: str) -> str:
        return self._templates.get((kind, guild_id)) or self._templates.get((kind, "*")) or self._default(kind)

    def has_guild_template(self, guild_id: str, kind: str) -> bool:
        return (kind, guild_id) in self._templates

    def _default(self, kind: str) -> str:
        return {
            "welcome": self._welcome,
            "role": self._role,
            "warning": self._warning,
        }.get(kind, "")

    @staticmethod
    def validate(template: str) -> bool:
        if len(template) > 1900:
            raise RenderError("Template exceeds Discord's 2000-character message limit.")
        return True

    def render(self, kind: str, guild_id: str, **variables: Any) -> str:
        """Render a template. Unknown/missing variables are rendered empty-safe."""
        unknown = set(variables) - self.VARIABLES
        if unknown:
            raise RenderError(f"Unknown template variables: {', '.join(sorted(unknown))}")
        template = self.get_guild_template(guild_id, kind)
        for key in self.VARIABLES:
            value = variables.get(key, "")
            template = template.replace("{{" + key + "}}", str(value))
        return template

    def render_safe(self, kind: str, guild_id: str, variables: Mapping[str, str]) -> str:
        return self.render(kind, guild_id, **dict(variables))

    def list_kinds(self) -> list[str]:
        return ["welcome", "role", "warning"]