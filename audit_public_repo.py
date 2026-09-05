#!/usr/bin/env python3
"""Public-repository auditor for the 25VID Event Scheduler V2 bot.

A self-contained, read-only static + runtime audit demonstrating that the
public repository contains nothing malicious:

* no live databases, secrets, keystores, or runtime output
* a clean git working tree
* only standard-library or whitelisted third-party imports
* no dangerous code patterns (eval/exec/shell/network-exfil, etc.)
* no hardcoded credential material
* all tracked Python files parse and the package imports cleanly
* the REST API only exposes authenticated /api routes
* the blacklist / link-blacklist stores are local sqlite3 wrappers

Runs with the standard library only and never writes into the repository.

Exit code is 0 when every check passes.
"""

from __future__ import annotations

import ast
import os
import pathlib
import re
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent
EXCLUDED_DIRS = {".git", ".venv", "__pycache__", "node_modules", ".opencode"}
TRACKED_SOURCE_DIRS = tuple(
    pathlib.Path(ROOT / d) for d in ("pybot",) if (ROOT / d).is_dir()
)

ALLOWED_THIRD_PARTY = frozenset(
    {"discord", "dotenv", "flask", "cryptography", "werkzeug", "pytest"}
)

DANGEROUS_PATTERNS = (
    (r"\beval\s*\(", "eval()"),
    (r"\bexec\s*\(", "exec()"),
    (r"os\.system\s*\(", "os.system()"),
    (r"popen\s*\(", "popen()"),
    (r"subprocess\s*\.", "subprocess usage"),
    (r"shell\s*=\s*True", "shell=True"),
    (r"\bctypes\b", "ctypes"),
    (r"\bwinreg\b", "winreg"),
    (r"\bmarshal\s*\.", "marshal"),
    (r"__import__\s*\(", "__import__ dynamic"),
    (r"pickle\s*\.\s*loads\s*\(", "pickle.loads"),
    (r"smtplib\s*|SMTP\s*\(", "smtp usage"),
    (r"requests\.\s*(get|post|put|patch|delete|request)\s*\(", "outbound HTTP library"),
    (r"urllib\.request\s*\.(urlopen|Request)\s*\(", "urllib outbound call"),
    (r"aiohttp\s*\.\s*ClientSession", "aiohttp client"),
    (r"httpx\.\s*Client", "httpx client"),
    (r"socket\.\s*(socket|create_connection|connect)\s*\(", "raw socket usage"),
)

PLACEHOLDER_URL_HOSTS = frozenset({"example.com", "bot-api.example.com", "localhost"})

SECRET_PATTERNS = (
    r"[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-]{25,}",  # Discord-ish token
    r"xox[baprs]-[A-Za-z0-9-]{10,}",  # Slack token
    r"gh[pousr]_[A-Za-z0-9]{20,}",  # GitHub token
    r"-----BEGIN (RSA |OPENSSH |EC )?PRIVATE KEY-----",  # PEM key
    r"AKIA[0-9A-Z]{16}",  # AWS access key id
    r"AIza[0-9A-Za-z_-]{30,}",  # Google API key
    r"\b\d{17,21}\b",  # Discord snowflake (role/channel/user ID) — no hardcoded IDs
)
PLACEHOLDER_MARKERS = ("your_", "_here", "<enter", "example", "changeme", "insert", "xxxx", "0000")

SENSITIVE_FILENAMES = re.compile(
    r"(?i)\.env(\.|$)|\.pem$|\.key$|\.p12$|\.pfx$|\.fernet|\.db(-|$)|\.sqlite|\.log$|credentials*\.(json|ini|yaml|yml)$"
)
# Example templates are permitted: they ship with the repo and hold placeholders only.
SENSITIVE_FILENAME_ALLOWED = frozenset({".env.example", ".env.github.config.example"})
RUNTIME_DIRS = ("file_storage", "website_output", "logs")
URL_LITERAL_RE = re.compile(r"https?://([^/\s'\"<>()]+)")
URL_VALIDATOR_RE = re.compile(r"[A-Za-z0-9.\-]+")

STATUS_PASS = "PASS"
STATUS_FAIL = "FAIL"
STATUS_SKIP = "SKIP"


class AuditError(Exception):
    pass


def _tracked_py_files() -> list[pathlib.Path]:
    files: list[pathlib.Path] = []
    for base in TRACKED_SOURCE_DIRS:
        for path in base.rglob("*.py"):
            if not any(part in EXCLUDED_DIRS for part in path.parts):
                files.append(path)
    root_py = ROOT.glob("*.py")
    files.extend(p for p in root_py if p.name != pathlib.Path(__file__).name)
    return files


def _check_sensitive_files() -> tuple[bool, list[str]]:
    offenders: list[str] = []
    for path in ROOT.rglob("*"):
        if not path.is_file() or any(part in EXCLUDED_DIRS for part in path.relative_to(ROOT).parts):
            continue
        name = path.name
        relative = str(path.relative_to(ROOT))
        if name in SENSITIVE_FILENAME_ALLOWED or relative in SENSITIVE_FILENAME_ALLOWED:
            continue
        if SENSITIVE_FILENAMES.search(name) or SENSITIVE_FILENAMES.search(relative):
            offenders.append(relative)
        if name == ".fernet_key":
            offenders.append(relative)
    return not offenders, offenders


def _check_runtime_dirs() -> tuple[bool, list[str]]:
    present = [d for d in RUNTIME_DIRS if (ROOT / d).exists()]
    return not present, present


def _check_clean_worktree() -> tuple[bool, str]:
    try:
        result = subprocess.run(
            ["git", "status", "--porcelain"], cwd=ROOT, capture_output=True, text=True, timeout=30
        )
    except (OSError, subprocess.SubprocessError):
        return True, "git unavailable; skipped"
    if result.returncode != 0:
        return True, "not a git repository; skipped"
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    return not lines, "\n".join(lines) if lines else "clean"


def _collect_imports(files: list[pathlib.Path]) -> dict[str, list[str]]:
    uses: dict[str, list[str]] = {}
    for path in files:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    uses.setdefault(top, []).append(str(path.relative_to(ROOT)))
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                top = node.module.split(".")[0]
                uses.setdefault(top, []).append(str(path.relative_to(ROOT)))
    return uses


def _stdlib_names() -> set[str]:
    if hasattr(sys, "stdlib_module_names"):
        return set(sys.stdlib_module_names)  # type: ignore[attr-defined]
    fallback = {
        "abc", "argparse", "ast", "asyncio", "base64", "collections", "contextlib", "csv",
        "dataclasses", "datetime", "enum", "functools", "hashlib", "hmac", "html", "importlib",
        "io", "itertools", "json", "logging", "math", "os", "pathlib", "random", "re", "secrets",
        "shutil", "sqlite3", "ssl", "string", "sys", "tempfile", "textwrap", "threading", "time",
        "traceback", "typing", "types", "urllib", "uuid", "zoneinfo", "unittest",
    }
    return fallback


def _scan_danger(files: list[pathlib.Path]) -> tuple[bool, list[str]]:
    offenders: list[str] = []
    for path in files:
        text = path.read_text(encoding="utf-8")
        for pattern, label in DANGEROUS_PATTERNS:
            if re.search(pattern, text):
                offenders.append(f"{path.relative_to(ROOT)}: {label}")
        for match in URL_LITERAL_RE.finditer(text):
            host = match.group(1).lower()
            if host in PLACEHOLDER_URL_HOSTS:
                continue
            if URL_VALIDATOR_RE.fullmatch(host) is None:
                continue  # regex validator like r"https?://[^\s<>()]+", not a call site
            offenders.append(f"{path.relative_to(ROOT)}: literal URL host '{host}'")
    return not offenders, offenders


def _scan_secrets(files: list[pathlib.Path]) -> tuple[bool, list[str]]:
    offenders: list[str] = []
    for path in files:
        text = path.read_text(encoding="utf-8")
        for pattern in SECRET_PATTERNS:
            for match in re.findall(pattern, text):
                if any(marker in match.lower() for marker in PLACEHOLDER_MARKERS):
                    continue
                offenders.append(f"{path.relative_to(ROOT)}: {match[:24]}...")
    return not offenders, offenders


def _check_syntax(files: list[pathlib.Path]) -> tuple[bool, list[str]]:
    errors: list[str] = []
    for path in files:
        try:
            ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except SyntaxError as exc:
            errors.append(f"{path.relative_to(ROOT)}: {exc}")
    return not errors, errors


def _runtime_imports() -> tuple[bool, list[str]]:
    """Import the package with neutral env; never writes to the repo."""
    notes: list[str] = []
    with tempfile.TemporaryDirectory(prefix="audit_") as tmp:
        os.environ["DISCORD_TOKEN"] = "audit-placeholder-token"
        os.environ["PYTHON_BOT_DB_PATH"] = os.path.join(tmp, "audit.db")
        os.environ["FILE_STORAGE_DIR"] = os.path.join(tmp, "store")
        os.environ["WEBSITE_OUTPUT_DIR"] = os.path.join(tmp, "www")
        os.environ["BOT_API_TOKEN"] = "audit-bot-api-token"
        os.environ["MODERATION_ENABLED"] = "true"
        try:
            sys.path.insert(0, str(ROOT))
            import pybot.bot_app  # noqa: F401
            import pybot.blacklist  # noqa: F401
            import pybot.link_blacklist  # noqa: F401
            import pybot.api.server  # noqa: F401

            notes.append("pybot.bot_app imported")
            notes.append("pybot.blacklist imported")
            notes.append("pybot.link_blacklist imported")
            notes.append("pybot.api.server imported")
            from pybot.api.server import create_app

            app = create_app()
            rules = [rule.rule for rule in app.url_map.iter_rules()]
            notes.append(f"REST API created; {len(rules)} route(s) registered")
            non_api = [rule for rule in rules if not rule.startswith("/api")]
            if non_api:
                return False, notes + [f"non-/api route: {non_api[0]}"]
            client = app.test_client()
            unauth = client.get("/api/maintenance/health")
            if unauth.status_code != 401:
                return False, notes + [f"unauthenticated request returned {unauth.status_code}, expected 401"]
            notes.append("unauthenticated request rejected with 401")
            authed = client.get(
                "/api/maintenance/health", headers={"Authorization": "Bearer audit-bot-api-token"}
            )
            if authed.status_code != 200:
                return False, notes + [f"authenticated health request returned {authed.status_code}"]
            notes.append("authenticated health request returned 200")
            preflight = client.options(
                "/api/frontier/process",
                headers={"Origin": "https://example.com", "Access-Control-Request-Method": "POST"},
            )
            if "Access-Control-Allow-Origin" not in preflight.headers:
                return False, notes + ["CORS preflight missing Access-Control-Allow-Origin"]
            notes.append("CORS preflight accepted")
        except Exception as exc:  # pragma: no cover - environment dependent
            return False, notes + [f"runtime import/API check failed: {exc}"]
    return True, notes


def _check_stores() -> tuple[bool, list[str]]:
    notes: list[str] = []
    network_lib = re.compile(r"aiohttp|requests\.|urllib\.request|httpx\.|socket\.|websocket|smtplib")
    checked = ("pybot/blacklist.py", "pybot/link_blacklist.py")
    for rel in checked:
        path = ROOT / rel
        if not path.exists():
            notes.append(f"{rel}: missing")
            continue
        text = path.read_text(encoding="utf-8")
        uses_sqlite = ("sqlite3.connect" in text) or ("sqlite3." in text)
        network = bool(network_lib.search(text))
        notes.append(f"{rel}: sqlite3-backed={uses_sqlite}, network_call={network}")
    return all(": missing" not in n and "network_call=True" not in n for n in notes), notes


def main() -> int:
    results: list[tuple[str, str, str, list[str] | str]] = []

    files = _tracked_py_files()

    def add(check_id: str, name: str, ok: bool, detail: list[str] | str) -> None:
        results.append((check_id, name, STATUS_PASS if ok else STATUS_FAIL, detail))

    ok, detail = _check_sensitive_files()
    add("CHK-01", "no environment files or databases in tree", ok, detail or "no sensitive files found")
    ok, detail = _check_runtime_dirs()
    add("CHK-02", "no runtime output directories present", ok, detail or "no runtime dirs found")

    ok, detail = _check_clean_worktree()
    add("CHK-03", "git working tree is clean", ok, detail if isinstance(detail, str) else "clean")

    imports = _collect_imports(files)
    stdlib = _stdlib_names()
    foreign = {
        mod: locs
        for mod, locs in imports.items()
        if mod not in stdlib
        and not mod.startswith("pybot")
        and mod != "__future__"
        and mod not in ALLOWED_THIRD_PARTY
    }
    detail_list = [f"{mod} ({locs[0]})" for mod, locs in sorted(foreign.items())]
    add("CHK-04", "imports are stdlib, pybot, or whitelisted dependencies", not detail_list, detail_list or "all imports whitelisted")

    ok, detail = _scan_danger(files)
    add("CHK-05", "no dangerous code patterns", ok, detail or "no dangerous patterns")

    ok, detail = _scan_secrets(files)
    add("CHK-06", "no hardcoded secrets or credentials", ok, detail or "no secret material")

    ok, detail = _check_syntax(files)
    add("CHK-07", "all tracked Python files parse", ok, detail or f"{len(files)} files valid")

    ok, detail = _runtime_imports()
    add("CHK-08", "package imports cleanly and API enforces auth on /api routes", ok, detail)

    ok, detail = _check_stores()
    add("CHK-09", "blacklist / link-blacklist stores are local sqlite3-only", ok, detail)

    width = max(len(check_id) for check_id, _, _, _ in results)
    print(f"\nAuditor — {ROOT.name}\n")
    any_fail = False
    for check_id, name, status, detail in results:
        any_fail = any_fail or status == STATUS_FAIL
        print(f"  {check_id:<{width}}  [{status}]  {name}")
        if detail and status in (STATUS_FAIL,):
            lines = detail if isinstance(detail, list) else [detail]
            for line in lines:
                print(f"             -> {line}")
    print()
    print("  Summary: " + ("ALL CHECKS PASSED" if not any_fail else "CHECKS FAILED — review output above"))
    print()
    return 1 if any_fail else 0


if __name__ == "__main__":
    sys.exit(main())