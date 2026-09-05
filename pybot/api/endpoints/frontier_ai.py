"""Frontier AI processing endpoints."""

from __future__ import annotations

from typing import Any, cast

from flask import Blueprint, request

from ..engine import LocalFrontierEngine, SUPPORTED_MODELS
from . import api_state, error_payload, require_fields

bp = Blueprint("frontier_ai", __name__, url_prefix="/api/frontier")

TASK_TYPES = ("reasoning", "synthesis", "creative", "analytical", "prediction")
PRIORITIES = ("low", "normal", "high", "critical")
_PROCESS_LIMIT = 4096
_BATCH_TASK_LIMIT = 500


@bp.post("/process")
def process_task() -> Any:
    """Process a complex task with the advanced frontier AI engine."""
    status, payload = require_fields(request.get_json(silent=True), {"taskType": str, "input": dict})

    if status is not None:
        return status

    task_type = cast(str, payload.get("taskType"))
    if task_type not in TASK_TYPES:
        return error_payload(422, "validation_error", f"taskType must be one of {', '.join(TASK_TYPES)}.")

    input_block = cast(dict, payload.get("input"))
    text = str(input_block.get("text") or "")
    if len(text) > _PROCESS_LIMIT:
        return error_payload(422, "validation_error", f"input.text exceeds the {_PROCESS_LIMIT} character limit.")

    complexity = payload.get("complexity", 1)
    if not isinstance(complexity, int) or isinstance(complexity, bool) or not (1 <= complexity <= 10):
        return error_payload(422, "validation_error", "complexity must be an integer between 1 and 10.")

    options = payload.get("advancedOptions") or {}
    if isinstance(options, dict) and options.get("model") not in (None, *SUPPORTED_MODELS):
        return error_payload(422, "validation_error", f"advancedOptions.model must be one of {', '.join(SUPPORTED_MODELS)}.")

    engine = LocalFrontierEngine()
    result = engine.process(payload)
    return error_payload(200, "ok", "Frontier processing completed.", result)


@bp.post("/batch")
def batch_process() -> Any:
    """Enqueue a large-scale batch of processing requests."""
    status, payload = require_fields(request.get_json(silent=True), {"tasks": list})

    if status is not None:
        return status

    tasks = cast(list, payload.get("tasks"))
    if not (1 <= len(tasks) <= _BATCH_TASK_LIMIT):
        return error_payload(422, "validation_error", f"tasks must contain between 1 and {_BATCH_TASK_LIMIT} items.")

    priority = payload.get("priority", "normal")
    if priority not in PRIORITIES:
        return error_payload(422, "validation_error", f"priority must be one of {', '.join(PRIORITIES)}.")

    callback = payload.get("callback")
    if callback is not None and not isinstance(callback, str):
        return error_payload(422, "validation_error", "callback must be a webhook URL string.")

    state = api_state()
    result = state.batches.enqueue(payload, len(tasks))
    return error_payload(200, "ok", "Batch enqueued for processing.", result)