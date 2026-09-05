from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import os

from dotenv import load_dotenv


load_dotenv()


@dataclass(frozen=True)
class Settings:
    token: str
    database_path: Path
    default_locale: str
    default_timezone: str
    log_level: str
    bot_status_messages: list[str]
    bot_status_rotation_minutes: int
    summary_delay_minutes: int
    cleanup_days_after_event: int
    unit_guild_ids: list[int]
    workshop_guild_ids: list[int]
    audit_log_channel_id: int
    bot_status_channel_id: int
    bug_report_channel_id: int
    unverified_role_id: int
    training_company_role_id: int
    verified_service_member_role_id: int
    training_company_barracks_channel_id: int
    loa_role_id: int
    bot_command_channel_id: int
    unverified_timeout_hours: int
    file_storage_dir: Path
    website_output_dir: Path
    encryption_enabled: bool
    data_retention_days: int
    moderation_enabled: bool
    auto_moderation_actions: bool
    gateway_latency_alert_ms: int
    api_enabled: bool
    api_host: str
    api_port: int
    api_token: str
    api_cors_origins: tuple[str, ...]


def _load_bot_status_messages() -> list[str]:
    raw_status_messages = os.getenv("BOT_STATUS_MESSAGES", "").strip()
    if not raw_status_messages:
        return ["25AD Events | /event create"]

    parsed_messages = [part.strip() for part in raw_status_messages.split("||") if part.strip()]
    return parsed_messages or ["25AD Events | /event create"]


def load_settings() -> Settings:
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        raise EnvironmentError("DISCORD_TOKEN is required.")

    database_path = Path(os.getenv("PYTHON_BOT_DB_PATH", "General.db")).expanduser()
    unit_guild_raw = os.getenv("UNIT_GUILD_ID", "").strip()
    unit_guild_ids = [int(g.strip()) for g in unit_guild_raw.split(",") if g.strip().isdigit()]
    workshop_guild_raw = os.getenv("WORKSHOP_GUILD_ID", "").strip()
    workshop_guild_ids = [int(g.strip()) for g in workshop_guild_raw.split(",") if g.strip().isdigit()]

    def _env_bool(name: str, default: bool) -> bool:
        raw = os.getenv(name, "").strip().lower()
        if not raw:
            return default
        return raw in {"1", "true", "yes", "on"}

    file_storage_dir = Path(os.getenv("FILE_STORAGE_DIR", "file_storage")).expanduser()
    website_output_dir = Path(os.getenv("WEBSITE_OUTPUT_DIR", "website_output")).expanduser()

    def _env_csv(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
        raw = os.getenv(name, "").strip()
        if not raw:
            return default
        return tuple(part.strip() for part in raw.split(",") if part.strip())

    return Settings(
        token=token,
        database_path=database_path,
        default_locale=os.getenv("BOT_DEFAULT_LOCALE", "en").strip() or "en",
        default_timezone=os.getenv("BOT_DEFAULT_TIMEZONE", "America/New_York").strip() or "America/New_York",
        log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
        bot_status_messages=_load_bot_status_messages(),
        bot_status_rotation_minutes=max(1, int(os.getenv("BOT_STATUS_ROTATION_MINUTES", "5"))),
        summary_delay_minutes=int(os.getenv("SUMMARY_DELAY_MINUTES", "30")),
        cleanup_days_after_event=int(os.getenv("CLEANUP_DAYS_AFTER_EVENT", "30")),
        unit_guild_ids=unit_guild_ids,
        workshop_guild_ids=workshop_guild_ids,
        audit_log_channel_id=int(raw) if (raw := os.getenv("AUDIT_LOG_CHANNEL_ID", "").strip()) and raw.isdigit() else 0,
        bot_status_channel_id=int(raw) if (raw := os.getenv("BOT_STATUS_CHANNEL_ID", "").strip()) and raw.isdigit() else 0,
        bug_report_channel_id=int(raw) if (raw := os.getenv("BUG_REPORT_CHANNEL_ID", "").strip()) and raw.isdigit() else 0,
        unverified_role_id=int(raw) if (raw := os.getenv("UNVERIFIED_ROLE_ID", "").strip()) and raw.isdigit() else 0,
        training_company_role_id=int(raw) if (raw := os.getenv("TRAINING_COMPANY_ROLE_ID", "").strip()) and raw.isdigit() else 0,
        verified_service_member_role_id=int(raw) if (raw := os.getenv("VERIFIED_SERVICE_MEMBER_ROLE_ID", "").strip()) and raw.isdigit() else 0,
        training_company_barracks_channel_id=int(raw) if (raw := os.getenv("TRAINING_COMPANY_BARRACKS_CHANNEL_ID", "").strip()) and raw.isdigit() else 0,
        loa_role_id=int(raw) if (raw := os.getenv("LOA_ROLE_ID", "").strip()) and raw.isdigit() else 0,
        bot_command_channel_id=int(raw) if (raw := os.getenv("BOT_COMMAND_CHANNEL_ID", "").strip()) and raw.isdigit() else 0,
        unverified_timeout_hours=max(1, int(os.getenv("UNVERIFIED_TIMEOUT_HOURS", "24"))),
        file_storage_dir=file_storage_dir,
        website_output_dir=website_output_dir,
        encryption_enabled=_env_bool("ENCRYPTION_ENABLED", False),
        data_retention_days=max(1, int(os.getenv("DATA_RETENTION_DAYS", "30"))),
        moderation_enabled=_env_bool("MODERATION_ENABLED", True),
        auto_moderation_actions=_env_bool("AUTO_MODERATION_ACTIONS", True),
        gateway_latency_alert_ms=max(100, int(os.getenv("GATEWAY_LATENCY_ALERT_MS", "2000"))),
        api_enabled=_env_bool("BOT_API_ENABLED", False),
        api_host=os.getenv("BOT_API_HOST", "127.0.0.1").strip() or "127.0.0.1",
        api_port=max(1, int(os.getenv("BOT_API_PORT", "8787"))),
        api_token=os.getenv("BOT_API_TOKEN", "").strip(),
        api_cors_origins=_env_csv("BOT_API_CORS_ORIGINS", ("*",)),
    )


SETTINGS = load_settings()
