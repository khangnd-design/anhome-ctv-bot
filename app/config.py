from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


BASE_DIR = Path(__file__).resolve().parent.parent


class AppConfig(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_host: str = "127.0.0.1"
    app_port: int = 8000
    database_url: str = f"sqlite+aiosqlite:///{(BASE_DIR / 'data' / 'anhome_bot.db').as_posix()}"

    llm_provider: str = "muse_web"
    muse_web_url: str = "https://muse.ai"
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "qwen2.5:7b"
    openai_base_url: str = ""
    openai_api_key: str = ""
    openai_model: str = "gpt-4o-mini"

    nhatrovn_base_url: str = "https://quanly.nhatrovn.vn/main/room-sale/init"
    nhatrovn_username: str = Field(default="", repr=False, exclude=True)
    nhatrovn_password: str = Field(default="", repr=False, exclude=True)
    nhatrovn_keepalive_minutes: int = Field(default=25, ge=1)
    dashboard_admin_username: str = "admin"
    dashboard_admin_password: str = Field(default="", repr=False, exclude=True)
    dashboard_session_secret: str = Field(default="", repr=False, exclude=True)
    public_base_url: str = ""
    hf_token: str = Field(default="", repr=False, exclude=True)
    hf_state_dataset_repo: str = ""
    state_encryption_key: str = Field(default="", repr=False, exclude=True)
    cloud_backup_interval_minutes: int = Field(default=30, ge=1)
    novnc_enabled: bool = False
    in_docker: bool = False
    browser_headless: bool = False
    selectors_config_path: str = "config/selectors.yaml"

    @property
    def data_dir(self) -> Path:
        path = BASE_DIR / "data"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def browser_profiles_dir(self) -> Path:
        path = self.data_dir / "browser_profiles"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def images_dir(self) -> Path:
        path = self.data_dir / "images"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def load_selectors(self) -> dict[str, Any]:
        selectors_path = Path(self.selectors_config_path)
        if not selectors_path.is_absolute():
            selectors_path = BASE_DIR / selectors_path
        if not selectors_path.exists():
            return {}
        with selectors_path.open("r", encoding="utf-8") as fh:
            return yaml.safe_load(fh) or {}


settings = AppConfig()
