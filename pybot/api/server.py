"""API server: application factory, middleware and lifecycle.

Builds the Flask application with:

* Bearer-token authentication (tiered rate limiting)
* Request-id tracing surfaced in responses and error payloads
* CORS handling with configurable origins
* Standardised JSON error responses
* Per-request metrics feeding the health endpoint

The :class:`ApiServer` runner wraps ``werkzeug.serving.make_server`` so the
HTTP layer can run on a background thread alongside the asyncio Discord bot.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

from flask import Flask, Response, g, jsonify, request

from .auth import _parse_tokens, TierLimiter
from .context import ApiContext
from .endpoints import register_blueprints
from .metrics import MetricsCollector
from .state import ApiState

LOGGER = logging.getLogger("event_scheduler.api")

ALLOWED_METHODS = ("GET", "POST", "PUT", "DELETE", "OPTIONS")
ALLOWED_HEADERS = "Authorization, Content-Type, X-Request-Id, If-None-Match"
DEFAULT_CORS_ORIGINS = ("*",)


def create_app(
    context: ApiContext | None = None,
    cors_origins: tuple[str, ...] = DEFAULT_CORS_ORIGINS,
    external_base_url: str = "https://bot-api.example.com",
) -> Flask:
    """Create and configure the API Flask application."""
    app = Flask(__name__, static_folder=None)

    tiers = TierLimiter()
    token_tiers = _parse_tokens()
    state = ApiState(
        context=context or ApiContext(),
        metrics=MetricsCollector(),
        tiers=tiers,
        token_tiers=token_tiers,
        external_base_url=external_base_url,
    )
    app.extensions["api"] = state  # type: ignore[index]

    _install_middleware(app)
    register_blueprints(app)
    _install_error_handlers(app)

    app.config["CORS_ORIGINS"] = tuple(cors_origins)
    app.config["AUTH_TOKENS"] = tuple(token_tiers.keys())
    return app


def _install_middleware(app: Flask) -> None:
    @app.before_request
    def _before_request() -> Response | None:
        if request.method == "OPTIONS":
            return None
        state: ApiState = app.extensions["api"]  # type: ignore[index]
        g.request_id = f"req_{int(time.time()*1000)}_{threading.get_ident()}"

        authorization = request.headers.get("Authorization", "")
        token = authorization.removeprefix("Bearer ").strip() if authorization.startswith("Bearer ") else ""
        if not token or token not in state.token_tiers:
            return _json_error(401, "unauthorized", "Valid Bearer token required.", {"hint": "Set BOT_API_TOKEN to enable."})

        tier = state.tier_for(token)
        allowed, remaining, retry_after = state.tiers.allow(token, tier)
        if not allowed:
            response = _json_error(
                429,
                "rate_limit_exceeded",
                f"Rate limit reached for tier '{tier}'. Retry after {retry_after}s.",
                {"tier": tier, "retryAfterSeconds": retry_after},
            )
            response.headers["Retry-After"] = str(retry_after)
            return response

        g.session = {"token": token, "tier": tier}
        g._api_started = time.perf_counter()
        return None

    @app.after_request
    def _after_request(response: Response) -> Response:
        state: ApiState = app.extensions["api"]  # type: ignore[index]

        origin = request.headers.get("Origin")
        cors = app.config["CORS_ORIGINS"]
        allow_origin = origin if origin and (cors == ("*",) or origin in cors) else "*"
        response.headers["Access-Control-Allow-Origin"] = allow_origin
        response.headers["Access-Control-Allow-Methods"] = ", ".join(ALLOWED_METHODS)
        response.headers["Access-Control-Allow-Headers"] = ALLOWED_HEADERS
        response.headers["Vary"] = "Origin"

        request_id = str(g.get("request_id", ""))
        if request_id:
            response.headers["X-Request-Id"] = request_id

        if request.method != "OPTIONS" and hasattr(g, "_api_started"):
            status = response.status_code
            latency_ms = (time.perf_counter() - g._api_started) * 1000.0
            path = request.path
            session = g.get("session", {})
            state.metrics.record(request.method, path, status, latency_ms)
            tier = str(session.get("tier", "standard"))
            response.headers["X-Rate-Limit-Tier"] = tier
            response.headers["X-Rate-Limit-Limit"] = str(state.tiers.limit_for(tier) or "unlimited")
            remaining = state.tiers.remaining(str(session.get("token", "")), tier)
            response.headers["X-Rate-Limit-Remaining"] = str(remaining) if remaining is not None else "unlimited"
        return response


def _json_error(status: int, code: str, message: str, details: Any = None) -> Response:
    body: dict[str, Any] = {"error": code, "message": message, "details": details, "requestId": str(g.get("request_id", ""))}
    response = jsonify(body)
    response.status_code = status
    return response


def _install_error_handlers(app: Flask) -> None:
    @app.errorhandler(404)
    def _not_found(_: Any) -> Response:
        return _json_error(404, "not_found", "The requested API route does not exist.")

    @app.errorhandler(405)
    def _method_not_allowed(_: Any) -> Response:
        return _json_error(405, "method_not_allowed", "Method not allowed for this route.")

    @app.errorhandler(500)
    def _internal(_: Any) -> Response:
        return _json_error(500, "internal_error", "Internal server error.")


class ApiServer:
    """Runs the Flask app on ``werkzeug`` within a daemon thread."""

    def __init__(self, app: Flask, host: str = "127.0.0.1", port: int = 8787) -> None:
        from werkzeug.serving import make_server

        self._server = make_server(host, port, app, threaded=True)
        self._thread: threading.Thread | None = None

    def serve_forever(self) -> None:
        self._server.serve_forever(poll_interval=0.5)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self.serve_forever, name="api-server", daemon=True)
        self._thread.start()
        LOGGER.info("API server thread started.")

    def shutdown(self) -> None:
        self._server.shutdown()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
        LOGGER.info("API server thread stopped.")

    @property
    def is_running(self) -> bool:
        return bool(self._thread is not None and self._thread.is_alive())


def main(app: Flask | None = None) -> None:
    """Standalone entrypoint: ``python -m pybot.api.server``."""
    from ..config import SETTINGS

    application = app or create_app()
    host = SETTINGS.api_host
    port = SETTINGS.api_port
    LOGGER.info("API server running at http://%s:%s", host, port)
    application.run(host=host, port=port, threaded=True, use_reloader=False)


if __name__ == "__main__":
    main()