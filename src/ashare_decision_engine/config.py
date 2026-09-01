from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field


class AppConfig(BaseModel):
    """Runtime settings that apply to every pipeline stage."""

    timezone: str = "Asia/Shanghai"
    decision_time: str = "08:30"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"


class StorageConfig(BaseModel):
    """Local paths are resolved relative to the repository root."""

    data_root: Path = Path("data")
    artifacts_root: Path = Path("artifacts")
    state_db: Path = Path("data/state/decision_engine.sqlite3")


class ProjectSettings(BaseModel):
    """Minimal bootstrap configuration.

    Provider and decision-policy settings remain versioned in YAML and receive
    their own typed models when their implementation lands.
    """

    app: AppConfig = Field(default_factory=AppConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)

    def resolve_path(self, path: Path, *, root: Path) -> Path:
        return path if path.is_absolute() else (root / path).resolve()


def load_settings(path: Path | None = None) -> ProjectSettings:
    """Load the project YAML without reading credentials.

    Secrets are intentionally excluded from project configuration. Provider
    adapters must obtain tokens from environment variables or an OS secret
    store at call time.
    """

    config_path = path or Path("configs/default.yaml")
    if not config_path.exists():
        return ProjectSettings()

    raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"Configuration root must be a mapping: {config_path}")
    return ProjectSettings.model_validate(raw)
