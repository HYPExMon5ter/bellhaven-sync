from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]

DEFAULT_BASE_URL = "https://analyst-assessment-production.up.railway.app"
BELLHAVEN_PARENT_NAME = "Bellhaven Senior Living (Parent Account)"


@dataclass(frozen=True)
class Settings:
    api_token: str
    website_url: str
    api_url: str
    db_path: Path

    @property
    def crm_browser_url(self) -> str:
        """Read-only CRM UI; account pages live at {crm_browser_url}/{account_id}."""
        return f"{self.website_url}/crm/{self.api_token}/accounts"


def load_settings() -> Settings:
    load_dotenv(PROJECT_ROOT / ".env")
    token = os.environ.get("BELLHAVEN_API_TOKEN", "").strip()
    if not token:
        raise RuntimeError("BELLHAVEN_API_TOKEN is not set (put it in .env or the environment).")
    base = os.environ.get("BELLHAVEN_BASE_URL", DEFAULT_BASE_URL).rstrip("/")
    db_path = Path(os.environ.get("BELLHAVEN_DB_PATH", PROJECT_ROOT / "data" / "bellhaven_sync.db"))
    return Settings(
        api_token=token,
        website_url=base,
        api_url=f"{base}/api/v1",
        db_path=db_path,
    )
