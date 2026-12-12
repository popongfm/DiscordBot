from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


@dataclass(frozen=True)
class BotConfig:
    discord_token: str
    discord_guild_id: int
    absence_channel_id: int
    member_log_channel_id: int
    google_sheet_id: str
    google_service_account_file: Path
    # The dedicated channel where registration requests wait for a decision.
    register_approval_channel_id: int
    # Who may decide. Optional: an unset role means "anyone with Manage Roles".
    register_approver_role_id: int | None = None
    # Where /voice-count posts its records. Optional so an existing deployment
    # without it still starts; the command explains what to set instead.
    voice_log_channel_id: int | None = None


def _required(name: str) -> str:
    value = os.getenv(name)
    if value is None or not value.strip():
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value.strip()


def _required_int(name: str) -> int:
    value = _required(name)
    try:
        return int(value)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be a Discord numeric ID") from exc


def _optional_int(name: str) -> int | None:
    value = os.getenv(name)
    if value is None or not value.strip():
        return None
    try:
        return int(value.strip())
    except ValueError as exc:
        raise RuntimeError(f"{name} must be a Discord numeric ID") from exc


def load_alert_webhook_url() -> str | None:
    """Optional Discord webhook for error/restart alerts (see alerts.py).

    Read separately from load_config so alerts can start before the rest of
    the config is validated, and report a broken .env too.
    """
    load_dotenv()
    value = os.getenv("ERROR_WEBHOOK_URL")
    return value.strip() if value and value.strip() else None


def load_config() -> BotConfig:
    load_dotenv()

    return BotConfig(
        discord_token=_required("DISCORD_TOKEN"),
        discord_guild_id=_required_int("DISCORD_GUILD_ID"),
        absence_channel_id=_required_int("ABSENCE_CHANNEL_ID"),
        member_log_channel_id=_required_int("MEMBER_LOG_CHANNEL_ID"),
        google_sheet_id=_required("GOOGLE_SHEET_ID"),
        google_service_account_file=Path(_required("GOOGLE_SERVICE_ACCOUNT_FILE")),
        register_approval_channel_id=_required_int("REGISTER_APPROVAL_CHANNEL_ID"),
        register_approver_role_id=_optional_int("REGISTER_APPROVER_ROLE_ID"),
        voice_log_channel_id=_optional_int("VOICE_LOG_CHANNEL_ID"),
    )
