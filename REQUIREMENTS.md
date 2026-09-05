# 25VID Event Scheduler Requirements

This repository runs the Python runtime under [bot.py](bot.py) and [pybot](pybot).

## Runtime Requirements

- Python 3.10 or newer

## Application Services

- Discord Bot API access with a valid bot token
- Local writable filesystem for the SQLite database files

## Required Discord Intents

Enable the following intents for the bot application:

- `GUILDS`
- `GUILD_MEMBERS`
- `GUILD_MESSAGES`
- `DIRECT_MESSAGES`
- `MESSAGE_CONTENT`

## Environment Configuration

Copy `.env.example` to `.env` and provide the following minimum environment values before starting the bot:

- `DISCORD_TOKEN`
- `BOT_DEFAULT_TIMEZONE`

Optional values (see `.env.example`):

- `PYTHON_BOT_DB_PATH`
- `UNIT_GUILD_ID` / `WORKSHOP_GUILD_ID` for faster guild-scoped slash command sync during setup
- `SUMMARY_DELAY_MINUTES`
- `CLEANUP_DAYS_AFTER_EVENT`
- `BOT_DEFAULT_LOCALE`
- `LOG_LEVEL`

## Python Package Dependencies

The source of truth for Python dependencies is [requirements.txt](requirements.txt).

### Production Dependencies

- `discord.py`
- `python-dotenv`

## Recommended Setup

1. Install Python 3.10+.
2. Upgrade pip to the recommended version: `python -m pip install --upgrade pip==26.1.1`.
3. Install Python dependencies with `pip install -r requirements.txt`.
4. Copy `.env.example` to `.env` and configure `DISCORD_TOKEN` and optionally `UNIT_GUILD_ID`.
5. Start the bot with `python bot.py`.