"""Custom agent management endpoints."""

from __future__ import annotations

import time
from typing import Any, cast

from flask import Blueprint, jsonify, request

from ..webhooks import webhook_secret
from . import api_state, error_payload, not_found, parse_float, parse_int, require_fields

bp = Blueprint("custom_agents", __name__, url_prefix="/api/agents")

PERSONALITIES = ("professional", "friendly", "technical", "custom")
RESPONSE_STYLES = ("concise", "detailed", "conversational")
LANGUAGES = ("en", "es", "fr", "de", "ja", "custom")
ADAPTATIONS = ("slow", "medium", "fast", "immediate")


@bp.post("/deploy")
def deploy_agent() -> Any:
    """Deploy a custom-built AI agent to one or more Discord servers."""
    status, payload = require_fields(request.get_json(silent=True), {"agentName": str, "behaviorProfile": dict, "capabilities": dict})

    if status is not None:
        return status

    if not (0 < len(cast(str, payload.get("agentName"))) <= 64):
        return error_payload(422, "validation_error", "agentName must be 1-64 characters.")

    profile = cast(dict, payload.get("behaviorProfile"))
    personality = cast(str, profile.get("personality") or "")
    response_style = cast(str, profile.get("responseStyle") or "")
    if personality not in PERSONALITIES:
        return error_payload(422, "validation_error", f"personality must be one of {', '.join(PERSONALITIES)}.")
    if response_style not in RESPONSE_STYLES:
        return error_payload(422, "validation_error", f"responseStyle must be one of {', '.join(RESPONSE_STYLES)}.")

    languages = profile.get("languages") or ["en"]
    if isinstance(languages, list):
        unknown = [lang for lang in languages if lang not in LANGUAGES]
        if unknown:
            return error_payload(422, "validation_error", f"Unsupported language(s): {', '.join(map(str, unknown))}.")

    deployment = payload.get("deployment") or {}
    valid, rate_limit = parse_int(deployment.get("rateLimits"), 1, 1000)
    if not valid:
        return error_payload(422, "validation_error", "rateLimits must be a number (1-1000).")
    deployment["rateLimits"] = rate_limit

    state = api_state()
    base_url = state.external_base_url
    result = state.agents.deploy(payload, base_url, webhook_secret()[:32])
    return error_payload(200, "ok", f"Agent '{result['agentId']}' deployed.", result)


@bp.put("/<agent_id>/behavior")
def update_behavior(agent_id: str) -> Any:
    """Live-update a deployed agent's behavior patterns."""
    state = api_state()
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return error_payload(400, "bad_request", "Request body must be a JSON object.")

    valid, learning_rate = parse_float(payload.get("learningRate", 0.1), 0.01, 0.99)
    if not valid:
        return error_payload(422, "validation_error", "learningRate must be a number between 0.01 and 0.99.")

    adaptation = payload.get("adaptationSpeed", "medium")
    if adaptation not in ADAPTATIONS:
        return error_payload(422, "validation_error", f"adaptationSpeed must be one of {', '.join(ADAPTATIONS)}.")

    result = state.agents.update_behavior(agent_id, payload)
    if result is None:
        return not_found("Agent", agent_id)
    return error_payload(200, "ok", f"Agent '{agent_id}' behavior updated.", result)


@bp.get("/<agent_id>/health")
def agent_health(agent_id: str) -> Any:
    """Health check endpoint advertised in the deploy response."""
    state = api_state()
    if state.agents.get(agent_id) is None:
        return not_found("Agent", agent_id)
    return jsonify(
        {
            "agentId": agent_id,
            "status": "healthy",
            "uptimeSeconds": round(state.context.agent_uptime_s()),
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
    )