from __future__ import annotations

import os
from dataclasses import dataclass, field

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Settings:
    db_path: str = field(default_factory=lambda: os.environ.get("DB_PATH", "app.db"))
    database_url: str = field(default_factory=lambda: os.environ.get("DATABASE_URL", "").strip())
    admin_handle: str = field(default_factory=lambda: os.environ.get("ADMIN_HANDLE", "admin"))
    cf_api_base: str = field(
        default_factory=lambda: os.environ.get("CF_API_BASE", "https://codeforces.com/api")
    )
    cf_min_interval_seconds: float = field(
        default_factory=lambda: float(os.environ.get("CF_MIN_INTERVAL_SECONDS", "2.1"))
    )
    sync_interval_seconds: float = field(
        default_factory=lambda: float(os.environ.get("SYNC_INTERVAL_SECONDS", "30.0"))
    )
    enable_background_sync: bool = field(
        default_factory=lambda: os.environ.get("ENABLE_BACKGROUND_SYNC", "1") == "1"
    )
    session_ttl_days: int = field(
        default_factory=lambda: int(os.environ.get("SESSION_TTL_DAYS", "30"))
    )

    @property
    def db_target(self) -> str:
        return self.database_url or self.db_path


def get_settings() -> Settings:
    return Settings()
