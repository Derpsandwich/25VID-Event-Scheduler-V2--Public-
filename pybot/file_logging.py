from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

load_dotenv()

_LOG_BASE_DIR = Path(os.getenv("FILE_LOG_DIR", "logs")).resolve()
_ERROR_LOG_DIR = _LOG_BASE_DIR / "errors"
_RETENTION_DAYS = max(1, int(os.getenv("FILE_LOG_RETENTION_DAYS", "30")))
_MAX_LOG_BYTES = 5 * 1024 * 1024  # 5 MB per file before rotation


def _ensure_dirs() -> None:
    _LOG_BASE_DIR.mkdir(parents=True, exist_ok=True)
    _ERROR_LOG_DIR.mkdir(parents=True, exist_ok=True)
    _cleanup_old_logs()


def _cleanup_old_logs() -> None:
    cutoff = datetime.now(timezone.utc) - timedelta(days=_RETENTION_DAYS)
    for log_file in _ERROR_LOG_DIR.glob("error_*.log"):
        try:
            stem = log_file.stem  # e.g. "error_2026-07-22" or "error_2026-07-22_1"
            date_part = stem.replace("error_", "")  # "2026-07-22" or "2026-07-22_1"
            # Strip any rotation suffix (e.g. "_1") after the date
            if "_" in date_part:
                date_part = date_part[:date_part.rfind("_")]
            file_date = datetime.strptime(date_part, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            if file_date < cutoff:
                log_file.unlink()
        except (ValueError, OSError):
            continue


def _rotate_if_needed(file_path: Path) -> None:
    """Rename error_YYYY-MM-DD.log → error_YYYY-MM-DD_N.log when it exceeds _MAX_LOG_BYTES."""
    if not file_path.exists() or file_path.stat().st_size < _MAX_LOG_BYTES:
        return
    stem = file_path.stem  # e.g. "error_2026-07-22"
    suffix = file_path.suffix  # ".log"
    parent = file_path.parent
    counter = 1
    while True:
        rotated = parent / f"{stem}_{counter}{suffix}"
        if not rotated.exists():
            file_path.rename(rotated)
            break
        counter += 1


def _today_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def log_error(
    *,
    bug_code: str,
    scope: str,
    error_type: str,
    error_detail: str,
    user_id: str,
    username: str,
    display_name: str,
    traceback_str: str | None = None,
    extra: dict[str, Any] | None = None,
) -> Path:
    _ensure_dirs()
    today = _today_str()
    file_path = _ERROR_LOG_DIR / f"error_{today}.log"
    _rotate_if_needed(file_path)

    entry: dict[str, Any] = {
        "timestamp": _now_iso(),
        "bug_code": bug_code,
        "scope": scope,
        "error_type": error_type,
        "error_detail": error_detail,
        "user_id": user_id,
        "username": username,
        "display_name": display_name,
    }
    if traceback_str:
        entry["traceback"] = traceback_str
    if extra:
        entry["extra"] = extra

    with open(file_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    return file_path


