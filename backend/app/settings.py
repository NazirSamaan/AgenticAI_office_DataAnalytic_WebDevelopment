"""Runtime settings, loaded server-side from backend/.env.

Secrets are held in SecretStr so they never appear in reprs, logs or tracebacks.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.errors import MissingApiKeyError

BACKEND_DIR = Path(__file__).resolve().parents[1]


def local_data_dir() -> Path:
    """The OS-local default data directory, ignoring NEXUS_DATA_DIR."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "NexusAI"
    return Path.home() / ".local" / "share" / "nexusai"


def _default_data_dir() -> Path:
    """Keep the live SQLite file out of the OneDrive-synced project folder.

    OneDrive can copy a file mid-write and corrupt a database; a local app-data
    directory avoids that. Override with NEXUS_DATA_DIR when needed.
    """
    override = os.environ.get("NEXUS_DATA_DIR")
    if override:
        return Path(override).expanduser()
    return local_data_dir()


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BACKEND_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    deepseek_api_key: SecretStr | None = None
    deepseek_base_url: str = "https://api.deepseek.com"
    nexus_data_dir: Path = Field(default_factory=_default_data_dir)
    nexus_log_level: str = "INFO"
    nexus_allow_no_key: bool = False
    # Kill switch for anything that would cost money. Also settable per-run as
    # NEXUS_DISABLE_PAID_CALLS=1, which is what smoke tests should use.
    nexus_disable_paid_calls: bool = False
    # Tighten the monthly hard cap for a single run (e.g. 0.02 for a live test).
    # It can only lower the configured cap; the loader rejects anything higher.
    nexus_hard_cap_bnd: float | None = None
    # Override the agents directory (acceptance runs use a throwaway directory
    # so temporary test agents never become production employees).
    nexus_agents_dir: Path | None = None
    # Background queue worker. Defaults on; a test or demo may switch it off.
    nexus_worker_enabled: bool = True
    # Where objective deliverables are written. Defaults to
    # <repo>/data/projects; tests point this at their own temp directory.
    nexus_deliverables_dir: Path | None = None
    # Cumulative spend guard across run-scoped/test databases. Defaults to
    # <repo>/data/spend-registry.json and is only active when the hard cap is
    # overridden for a test run.
    nexus_spend_registry: Path | None = None

    @property
    def db_path(self) -> Path:
        return self.nexus_data_dir / "nexus.db"

    def get_api_key(self) -> str:
        return self.deepseek_api_key.get_secret_value() if self.deepseek_api_key else ""

    def require_api_key(self) -> str:
        """Startup gate. Fails clearly, never echoes the key."""
        key = self.get_api_key()
        if key:
            return key
        if self.nexus_allow_no_key:
            return ""
        raise MissingApiKeyError(
            "DEEPSEEK_API_KEY is not set.\n"
            "  1. Copy backend/.env.example to backend/.env\n"
            "  2. Put your key on the DEEPSEEK_API_KEY= line\n"
            "  3. Restart the server\n"
            "The key is read server-side only and is never sent to the browser."
        )


def get_settings() -> Settings:
    return Settings()
