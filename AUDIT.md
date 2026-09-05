# Public Repository Audit

This repository is the **public viewing** of the 25VID Event Scheduler V2 bot.
It contains the full source tree and all function examples from the **latest
build**, which may not yet be published or instanced on every server.

## What Is Not Present Here

The following operational components are intentionally **not included** in this
public repository:

- The **active blacklist database** and its live records
- The **link-blacklist database** and its live records
- Any other runtime SQLite databases (events, guilds, templates, onboarding,
  LoA, statistics)
- Live bot tokens, API credentials, or environment secrets
- Deployment infrastructure (webhook server, GitHub Actions, deploy
  notifications)
- Runtime file storage, encrypted keys (`.fernet_key`), website output, and
  logs

These are generated and maintained per deployment. The repositories themselves
are a normal part of the running bot; their data simply is not distributed.

Everything else — every command, agent, API endpoint, and integration — is
represented here with working examples so the public surface can be reviewed
end-to-end.

## Auditor

[`audit_public_repo.py`](audit_public_repo.py) is a self-contained, read-only
static-and-runtime auditor that verifies the repository contains nothing
malicious. It runs from the standard library alone and never writes to the
repository.

Run it with:

```bash
python audit_public_repo.py
```

### Checks performed

| Check | What it verifies |
| ----- | ---------------- |
| CHK-01 | No environment files, runtime databases (`*.db`, `*.sqlite*`), keystores (`.fernet_key`, `*.pem`, `*.key`), or credentials anywhere in the tree |
| CHK-02 | No runtime output directories present (`file_storage/`, `website_output/`, `logs/`) |
| CHK-03 | The git working tree is clean — everything you see is everything that exists |
| CHK-04 | Every Python import resolves to the standard library, the bot's own packages, or a whitelisted dependency (`discord`, `python-dotenv`, `flask`, `cryptography`, `werkzeug`) |
| CHK-05 | No dangerous code patterns: `eval`, `exec`, `os.system`, `subprocess` with shell, `ctypes`, `winreg`, `marshal`, `__import__`, network-exfil libraries — only `example.com` placeholder URLs exist |
| CHK-06 | No hardcoded secrets, credential material, or Discord server/channel/role IDs (snowflakes) in tracked source |
| CHK-07 | Every tracked Python file parses and is syntactically valid |
| CHK-08 | The full `pybot` package imports cleanly; the REST API registers only `/api/*` routes, rejects unauthenticated requests with `401`, and answers CORS preflights |
| CHK-09 | The blacklist and link-blacklist modules are pure local `sqlite3` stores with no network behavior |

A failed check is reported with the file responsible. An exit code of `0`
means all checks passed.