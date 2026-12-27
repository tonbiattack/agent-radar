from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from agent_radar.config import AppConfig
from agent_radar.storage import Database


@pytest.fixture
def now() -> datetime:
    return datetime(2026, 1, 15, 12, 0, tzinfo=UTC)


@pytest.fixture
def notes_dir(tmp_path: Path) -> Path:
    path = tmp_path / "notes"
    path.mkdir()
    return path


@pytest.fixture
def config(tmp_path: Path, notes_dir: Path) -> AppConfig:
    return AppConfig.model_validate(
        {
            "general": {"timezone": "UTC"},
            "collectors": {
                "local": {
                    "enabled": True,
                    "roots": [{"path": str(notes_dir), "sensitivity": "normal"}],
                },
                "github": {"enabled": False},
            },
        }
    )


@pytest.fixture
def db(tmp_path: Path) -> Database:
    database = Database(tmp_path / "agent-radar.db")
    try:
        yield database
    finally:
        database.close()
