"""Copilot Studio Labs integration endpoints."""

from __future__ import annotations

from typing import Any, cast

from flask import Blueprint, request

from . import api_state, error_payload, not_found, parse_int, require_fields

bp = Blueprint("copilot_studio_labs", __name__, url_prefix="/api/copilot")

MODEL_TYPES = ("gpt-4", "claude-3", "custom-innovative")
EXPERIMENT_TYPES = ("prompt-engineering", "fine-tuning", "behavior-analysis")
SAFETY_LEVELS = ("standard", "enhanced", "maximum")


@bp.post("/experiments")
def create_experiment() -> Any:
    """Initiate a new AI experiment in a controlled lab environment."""
    status, payload = require_fields(request.get_json(silent=True), {"modelType": str, "experimentType": str, "safetyLevel": str})

    if status is not None:
        return status

    state = api_state()
    model_type = cast(str, payload.get("modelType"))
    experiment_type = cast(str, payload.get("experimentType"))
    safety_level = cast(str, payload.get("safetyLevel"))
    if model_type not in MODEL_TYPES:
        return error_payload(422, "validation_error", f"modelType must be one of {', '.join(MODEL_TYPES)}.")
    if experiment_type not in EXPERIMENT_TYPES:
        return error_payload(422, "validation_error", f"experimentType must be one of {', '.join(EXPERIMENT_TYPES)}.")
    if safety_level not in SAFETY_LEVELS:
        return error_payload(422, "validation_error", f"safetyLevel must be one of {', '.join(SAFETY_LEVELS)}.")

    valid, duration_hours = parse_int(payload.get("duration"), 1, 168)
    if not valid:
        return error_payload(422, "validation_error", "duration must be a number of hours (1-168).")

    server_id = cast(str, payload.get("serverId") or "")
    if len(server_id) > 256:
        return error_payload(422, "validation_error", "serverId is too long.")

    record = state.experiments.create(
        {"modelType": model_type, "experimentType": experiment_type, "safetyLevel": safety_level, "duration": duration_hours}
    )
    return error_payload(200, "ok", f"Experiment '{record['experimentId']}' initiated.", record)


@bp.get("/experiments/<experiment_id>/status")
def experiment_status(experiment_id: str) -> Any:
    """Monitor real-time progress of a running AI experiment."""
    state = api_state()
    record = state.experiments.status(experiment_id)
    if record is None:
        return not_found("Experiment", experiment_id)
    return error_payload(200, "ok", "Experiment status retrieved.", record)