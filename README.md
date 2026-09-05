# 25VID Event Scheduler V2

A high‑performance Discord event management bot built for organized groups, gaming units, and community servers.

## Overview

- 25VID Event Scheduler V2 is a custom Discord bot designed to streamline event creation, attendance tracking, reminders, and automated lifecycle management for structured communities. It eliminates manual admin work by standardizing scheduling, participation workflows, and follow‑up reporting.
- The bot automatically syncs slash commands on startup and generates default templates using SQLite, ensuring a smooth and consistent setup across servers.
- Built with reliability and active development in mind, it receives frequent updates, safeguards, and security improvements to maintain operational readiness.

This repository contains the **public‑safe subset** of the bot. The recruitment, drive‑builder, radio, ticket, and tag‑system components have been removed and the deployment tooling (webhook server, GitHub Actions, deploy notifications) is not included.

### Public Viewing Boundary

This is a public viewing of the latest build. It contains every function and
working example from the current build, but that build may **not yet be
published or instanced on every server** — features here may differ from what
a given Discord server is currently running.

The following operational data is **intentionally not present** in this
repository:

- The **active blacklist database** and its live records
- The **link‑blacklist database** and its live records
- Any other runtime SQLite databases or generated data
- Live bot tokens, API credentials, keystores (`.fernet_key`), logs, and
  deployment secrets

The repository is audited to confirm nothing malicious is present. See
[`AUDIT.md`](AUDIT.md) for the boundary and run
[`audit_public_repo.py`](audit_public_repo.py) to verify it yourself:

### Key Features

## Event Creation & Scheduling

- Slash‑command event creation with timezone‑aware scheduling
- Automatic reminders, closures, summaries, and recurrence handling
- Unique event IDs (short + full) for easy management and deletion

## User Interaction & Signups

- Button‑based or dropdown‑menu signups depending on template style
- Server‑specific display names captured from guild interactions
- FIFO waitlist with automatic promotion when slots open

## Templates & Sharing

- Shareable event templates
- Template import/export system
- Default templates auto‑created on startup

## Data, Storage & Integrations

- Participation statistics with CSV export
- SQLite storage for Python‑only hosting environments
- Multi‑server support for a single bot instance
- Active Database health status

## Advanced Systems

- Version 2 component‑based message system
- Leave of absence tracking and management
- Member onboarding with unverified‑member verification timers

## Per-Server Configuration

One bot instance can serve many Discord servers at once. Every server keeps its
own independent configuration, so the same bot in a unit server and a workshop
server can run with different functions, channels, and rules:

- **Per-guild settings** stored in SQLite keyed by server ID — locale,
  timezone, allowed event channels, creator roles/users, summary and stats
  channels, and default reminder behavior
- **`/event config`** lets each server's admins tune timezone, channels, and
  posting rules locally without affecting any other server
- **Server-specific templates** — every guild has its own default event
  template and template library, with template names unique per server
- **Per-guild response templates** — welcome, warning, and role-change messages
  can differ from server to server
- **Scoped command sync** — `UNIT_GUILD_ID` / `WORKSHOP_GUILD_ID` speed up
  guild-scoped slash-command registration for your primary servers
- **Isolated storage** — files, attachments, and community pages live in
  per-guild directories, and cleanup runs independently per server on leave or
  removal
- **Targeted AI deployments** — experiments and custom agents accept a
  `serverId`, so AI capabilities can be scoped to specific servers only

## Intelligence & Security

- AI moderation engines for profanity, phishing links, spam, raid, and mention flooding
- Behavior analytics with rapid‑join and role‑change detection
- Server health scoring and response‑template customization per guild
- Event bus with gateway health monitoring and latency alerts
- Password‑less encrypted file storage (optional) and per‑guild file layout

## REST API

- Enterprise‑grade Flask API exposing the advanced AI capabilities
- Copilot Studio Labs experiment management with real‑time progress tracking
- Custom agent deployment and live behavior tuning
- Frontier AI processing (reasoning, synthesis, creative, analytical, prediction) with batch jobs
- Maintenance mode control and comprehensive system health monitoring
- Bearer‑token authentication with tiered rate limiting, CORS, request tracing, and signed webhooks
- Enable with `BOT_API_ENABLED=true` in your environment; full reference at [pybot/api/documentation/api-overview.md](pybot/api/documentation/api-overview.md)

## Data Privacy

- GDPR/CCPA‑aligned deletion protocols on member leave and guild removal
- Configurable data retention windows
- Optional at‑rest encryption for stored Discord data

## Help & Discovery

- `/help` and `/commands` slash commands documenting capabilities inline
- `/website build` generates a shareable community overview page

## Tech Stack

| Component | Technology |
| ----------- | ------------- |
| Primary Runtime | Python 3.10+ |
| Discord Library | discord.py 2.x |
| Database | SQLite |
| REST API | Flask |
| Optional Encryption | cryptography |

## License

This project is licensed under the **Custom Proprietary Software License — All Rights Reserved**.