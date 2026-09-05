"""API blueprints for the 25VID Event Scheduler bot."""

from __future__ import annotations

from typing import Any

from flask import Flask, current_app, g, jsonify

from ..state import ApiState


def api_state() -> ApiState:
    """Shortcut to the shared state bundle for the running app."""
    return current_app.extensions["api"]  # type: ignore[index]


def request_id() -> str:
    return str(g.get("request_id", ""))


def error_payload(
    status: int,
    error_code: str,
    message: str,
    details: Any = None,
) -> tuple[Any, int]:
    payload: dict[str, Any] = {
        "error": error_code,
        "message": message,
        "details": details,
        "requestId": request_id(),
    }
    return jsonify(payload), status


def require_fields(payload: Any, fields: dict[str, type] | set[str]) -> tuple[Any, dict[str, Any]]:
    """Validate presence (and basic types) of required fields.

    Returns ``(None, values)`` on success or a Flask error tuple otherwise.
    """
    if not isinstance(payload, dict):
        return error_payload(400, "bad_request", "Request body must be a JSON object."), {}
    if isinstance(fields, set):
        missing = [f for f in fields if payload.get(f) in (None, "")]
    else:
        missing = []
        for f, expected in fields.items():
            value = payload.get(f)
            if value in (None, ""):
                missing.append(f)
            elif expected is not None and not isinstance(value, expected):
                return (
                    error_payload(400, "validation_error", f"Field '{f}' must be of type {expected.__name__}."),
                    {},
                )
    if missing:
        return error_payload(400, "validation_error", f"Missing required field(s): {', '.join(missing)}."), {}
    return None, payload


def not_found(kind: str, identifier: str) -> tuple[Any, int]:
    return error_payload(404, "not_found", f"{kind} '{identifier}' does not exist.")


def parse_int(value: Any, low: int, high: int) -> tuple[bool, int]:
    """Parse ``value`` as an int clamped to ``[low, high]``.

    Returns ``(True, parsed)`` on success or ``(False, low)`` when the value
    is missing/malformed (callers turn the False into a 422 response).
    """
    if isinstance(value, bool):
        return False, low
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return False, low
    return True, max(low, min(high, parsed))


def parse_float(value: Any, low: float, high: float) -> tuple[bool, float]:
    """Parse ``value`` as a float clamped to ``[low, high]``."""
    if isinstance(value, bool):
        return False, low
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return False, low
    return True, max(low, min(high, parsed))


def bad_event(payload: Any, status: int = 422) -> tuple[Any, int]:
    return error_payload(status, "operation_failed", "The requested operation could not be completed.", payload)


def register_blueprints(app: Flask) -> None:
    from . import copilot_studio_labs, custom_agents, frontier_ai, maintenance

    for blueprint in (
        copilot_studio_labs.bp,
        custom_agents.bp,
        frontier_ai.bp,
        maintenance.bp,
    ):
        app.register_blueprint(blueprint)