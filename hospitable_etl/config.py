from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


def _csv_env(name: str) -> Optional[set[str]]:
    value = os.getenv(name, "").strip()
    if not value:
        return None
    return {item.strip().lower() for item in value.split(",") if item.strip()}


@dataclass(frozen=True)
class Settings:
    api_token: str
    base_url: str = "https://public.api.hospitable.com/v2"
    lookback_hours: int = 48
    page_size: int = 100
    output_dir: Path = Path("output")
    log_level: str = "INFO"
    source_include: Optional[set[str]] = None
    source_exclude: Optional[set[str]] = None
    guest_group_window_minutes: int = 15
    property_ids: Optional[list[str]] = None
    property_batch_size: int = 50
    max_reservations: Optional[int] = None
    ai_analysis_enabled: bool = True
    gemini_api_key: Optional[str] = None
    gemini_model: str = "gemini-3.5-flash"
    ai_analysis_max_conversation_chars: int = 12000
    # Project-local copy of the workbook mapping. This keeps scheduled runs from
    # depending on a user-specific Downloads path.
    team_mapping_file: Optional[Path] = Path("data") / "listing_id_internal_name.csv"

    @classmethod
    def from_env(cls) -> "Settings":
        token = os.getenv("HOSPITABLE_API_TOKEN", "").strip()
        if not token:
            raise ValueError("Missing required environment variable HOSPITABLE_API_TOKEN.")

        return cls(
            api_token=token,
            base_url=os.getenv("HOSPITABLE_BASE_URL", cls.base_url).rstrip("/"),
            lookback_hours=_lookback_hours_env(cls.lookback_hours),
            page_size=int(os.getenv("PAGE_SIZE", cls.page_size)),
            output_dir=Path(os.getenv("OUTPUT_DIR", str(cls.output_dir))),
            log_level=os.getenv("LOG_LEVEL", cls.log_level).upper(),
            source_include=_csv_env("SOURCE_INCLUDE"),
            source_exclude=_csv_env("SOURCE_EXCLUDE"),
            guest_group_window_minutes=int(
                os.getenv("GUEST_GROUP_WINDOW_MINUTES", cls.guest_group_window_minutes)
            ),
            property_ids=_list_env("PROPERTY_IDS"),
            property_batch_size=int(os.getenv("PROPERTY_BATCH_SIZE", cls.property_batch_size)),
            max_reservations=_optional_int_env("MAX_RESERVATIONS"),
            ai_analysis_enabled=_bool_env("AI_ANALYSIS_ENABLED", cls.ai_analysis_enabled),
            gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip() or None,
            gemini_model=os.getenv("GEMINI_MODEL", cls.gemini_model).strip() or cls.gemini_model,
            ai_analysis_max_conversation_chars=int(
                os.getenv(
                    "AI_ANALYSIS_MAX_CONVERSATION_CHARS",
                    cls.ai_analysis_max_conversation_chars,
                )
            ),
            team_mapping_file=_optional_path_env(
                "TEAM_MAPPING_FILE",
                cls.team_mapping_file,
            ),
        )


def _list_env(name: str) -> Optional[list[str]]:
    value = os.getenv(name, "").strip()
    if not value:
        return None
    return [item.strip() for item in value.split(",") if item.strip()]


def _optional_int_env(name: str) -> Optional[int]:
    value = os.getenv(name, "").strip()
    return int(value) if value else None


def _bool_env(name: str, default: bool) -> bool:
    value = os.getenv(name, "").strip().lower()
    if not value:
        return default
    return value in {"1", "true", "yes", "y", "on"}


def _lookback_hours_env(default: int) -> int:
    value = os.getenv("LOOKBACK_HOURS", "").strip()
    if value:
        return int(value)

    # Backward compatibility for old .env files. New runs should prefer hours
    # because the analytics window is exactly 48 hours, not calendar days.
    legacy_days = os.getenv("LOOKBACK_DAYS", "").strip()
    if legacy_days:
        return int(legacy_days) * 24

    return default


def _optional_path_env(name: str, default: Optional[Path]) -> Optional[Path]:
    value = os.getenv(name, "").strip()
    if value:
        return Path(value)
    return default
