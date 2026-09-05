"""Webhook signing helpers.

Callbacks supplied to long-running endpoints (batch processing, experiments)
are signed with HMAC-SHA256 so the receiving service can verify the payload
originated from this API and was not tampered with in transit.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

from ..config import SETTINGS


def sign_payload(payload: bytes, secret: str) -> str:
    """Return an ``sha256=<hex>`` signature for a raw payload."""
    digest = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def sign_json(payload: Any, secret: str) -> str:
    """Encode a JSON object to bytes and sign it."""
    return sign_payload(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8"), secret)


def verify_signature(payload: bytes, signature: str, secret: str) -> bool:
    """Verify a candidate signature against the computed one (constant time)."""
    if not signature or not secret:
        return False
    expected = sign_payload(payload, secret)
    return hmac.compare_digest(expected, signature)


def verify_json(payload: Any, signature: str, secret: str) -> bool:
    return verify_signature(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8"),
        signature,
        secret,
    )


def webhook_secret() -> str:
    """Derive a stable signing secret from the configured API token."""
    return (SETTINGS.api_token or "api-webhook-signing-secret").encode("utf-8").hex()