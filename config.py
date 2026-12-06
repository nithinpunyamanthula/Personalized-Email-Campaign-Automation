"""Configuration management for the Personalized Email Campaign application."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


BASE_DIR = Path(__file__).resolve().parent


def _parse_bool(value: str | None, default: bool) -> bool:
    """Parse a string environment variable into a boolean."""
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_int(value: str | None, default: int, name: str) -> int:
    """Parse a string environment variable into an integer."""
    if value is None or value.strip() == "":
        return default
    try:
        return int(value.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid integer for configuration '{name}': {value!r}") from exc


def _parse_float(value: str | None, default: float, name: str) -> float:
    """Parse a string environment variable into a float."""
    if value is None or value.strip() == "":
        return default
    try:
        return float(value.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid float for configuration '{name}': {value!r}") from exc


def _resolve_path(raw_path: str | None, default_rel_path: str) -> Path:
    """Resolve a configured path relative to the project root if not absolute."""
    chosen = raw_path.strip() if raw_path and raw_path.strip() else default_rel_path
    path = Path(chosen)
    if not path.is_absolute():
        path = BASE_DIR / path
    return path


@dataclass(frozen=True)
class CampaignConfig:
    """Immutable configuration settings for the email campaign."""

    smtp_server: str
    smtp_port: int
    use_tls: bool
    sender_email: str
    sender_name: str
    gmail_app_password: str
    dry_run: bool
    batch_size: int
    send_delay_seconds: float
    max_retries: int
    retry_backoff_seconds: float
    smtp_timeout_seconds: int
    input_csv_path: Path
    log_csv_path: Path
    dry_run_log_csv_path: Path
    app_log_path: Path

    def validate_for_live_send(self) -> None:
        """Validate that required SMTP credentials and settings exist for live sending."""
        errors: list[str] = []

        if not self.smtp_server:
            errors.append("SMTP_SERVER must not be empty.")
        if self.smtp_port <= 0 or self.smtp_port > 65535:
            errors.append(f"SMTP_PORT must be between 1 and 65535 (got {self.smtp_port}).")
        if not self.sender_email or self.sender_email == "your_email@gmail.com":
            errors.append("SENDER_EMAIL is missing or still set to the placeholder value in .env.")
        if (
            not self.gmail_app_password
            or self.gmail_app_password == "your_16_char_app_password"
        ):
            errors.append(
                "GMAIL_APP_PASSWORD is missing or still set to the placeholder value in .env."
            )
        if self.batch_size < 0:
            errors.append("BATCH_SIZE cannot be negative.")
        if self.send_delay_seconds < 0:
            errors.append("SEND_DELAY_SECONDS cannot be negative.")
        if self.max_retries < 0:
            errors.append("MAX_RETRIES cannot be negative.")

        if errors:
            raise ValueError("Configuration validation failed:\n- " + "\n- ".join(errors))


def load_config(
    env_path: Path | None = None,
    dry_run_override: bool | None = None,
    input_csv_override: Path | None = None,
    send_delay_override: float | None = None,
) -> CampaignConfig:
    """Load campaign configuration from environment variables and an optional .env file.

    Args:
        env_path: Optional path to a .env file. Defaults to <project_root>/.env.
        dry_run_override: Optional CLI override for dry-run mode.
        input_csv_override: Optional CLI override for the candidate CSV path.
        send_delay_override: Optional CLI override for delay between emails in seconds.

    Returns:
        A validated CampaignConfig instance.
    """
    target_env = env_path or (BASE_DIR / ".env")
    if target_env.exists():
        load_dotenv(dotenv_path=target_env, override=False)

    dry_run = _parse_bool(os.getenv("DRY_RUN"), default=True)
    if dry_run_override is not None:
        dry_run = dry_run_override

    send_delay = _parse_float(os.getenv("SEND_DELAY_SECONDS"), default=1.5, name="SEND_DELAY_SECONDS")
    if send_delay_override is not None:
        if send_delay_override < 0:
            raise ValueError("Send delay cannot be negative.")
        send_delay = send_delay_override

    input_csv_path = (
        input_csv_override.resolve()
        if input_csv_override is not None
        else _resolve_path(os.getenv("INPUT_CSV_PATH"), "data/candidate_list_100.csv")
    )

    return CampaignConfig(
        smtp_server=os.getenv("SMTP_SERVER", "smtp.gmail.com").strip() or "smtp.gmail.com",
        smtp_port=_parse_int(os.getenv("SMTP_PORT"), default=587, name="SMTP_PORT"),
        use_tls=_parse_bool(os.getenv("USE_TLS"), default=True),
        sender_email=os.getenv("SENDER_EMAIL", "").strip(),
        sender_name=os.getenv("SENDER_NAME", "Team VBIT").strip() or "Team VBIT",
        gmail_app_password=os.getenv("GMAIL_APP_PASSWORD", "").replace(" ", "").strip(),
        dry_run=dry_run,
        batch_size=_parse_int(os.getenv("BATCH_SIZE"), default=0, name="BATCH_SIZE"),
        send_delay_seconds=send_delay,
        max_retries=_parse_int(os.getenv("MAX_RETRIES"), default=3, name="MAX_RETRIES"),
        retry_backoff_seconds=_parse_float(
            os.getenv("RETRY_BACKOFF_SECONDS"), default=5.0, name="RETRY_BACKOFF_SECONDS"
        ),
        smtp_timeout_seconds=_parse_int(
            os.getenv("SMTP_TIMEOUT_SECONDS"), default=30, name="SMTP_TIMEOUT_SECONDS"
        ),
        input_csv_path=input_csv_path,
        log_csv_path=_resolve_path(os.getenv("LOG_CSV_PATH"), "logs/email_campaign_log.csv"),
        dry_run_log_csv_path=_resolve_path(
            os.getenv("DRY_RUN_LOG_CSV_PATH"), "logs/dry_run_campaign_log.csv"
        ),
        app_log_path=_resolve_path(os.getenv("APP_LOG_PATH"), "logs/campaign.log"),
    )
