"""Issue #1: CLI, SQLite, shared models and configuration foundation."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agent_radar.cli import app
from agent_radar.config import load_config
from agent_radar.models import Observation
from agent_radar.storage import Database
from agent_radar.util import sha256_text


def _observation(source_id: str = "note:1", text: str = "hello") -> Observation:
    return Observation(
        id="",
        source_type="local",
        source_id=source_id,
        source_uri=f"local:{source_id}",
        collected_at=datetime(2026, 1, 15, 12, 0, tzinfo=UTC),
        content_hash=sha256_text(text),
        text_redacted=text,
    )


def test_upsert_same_source_id_does_not_duplicate(db: Database) -> None:
    first_id, created = db.upsert_observation(_observation())
    second_id, changed = db.upsert_observation(_observation(text="hello again"))

    assert created is True
    assert changed is True
    assert first_id == second_id
    assert db.count("observations") == 1
    stored = db.get_observation(first_id)
    assert stored is not None
    assert stored.text_redacted == "hello again"


def test_reinitializing_database_keeps_data(tmp_path: Path) -> None:
    path = tmp_path / "agent-radar.db"
    database = Database(path)
    database.upsert_observation(_observation())
    database.close()

    reopened = Database(path)
    try:
        assert reopened.count("observations") == 1
        assert reopened.schema_version() >= 1
    finally:
        reopened.close()


def test_init_doctor_and_reinit_keep_data(tmp_path: Path) -> None:
    config_path = tmp_path / "config" / "config.toml"
    data_dir = tmp_path / "data"
    runner = CliRunner()
    global_options = ["--config", str(config_path), "--data-dir", str(data_dir)]

    result = runner.invoke(app, [*global_options, "init"])
    assert result.exit_code == 0, result.output
    assert config_path.exists()
    assert (data_dir / "agent-radar.db").exists()
    assert "config:" in result.output

    database = Database(data_dir / "agent-radar.db")
    database.upsert_observation(_observation())
    database.close()

    result = runner.invoke(app, [*global_options, "init"])
    assert result.exit_code == 0, result.output
    assert "already exists" in result.output

    result = runner.invoke(app, [*global_options, "doctor", "--json"])
    assert result.exit_code == 0, result.output
    info = json.loads(result.output)
    assert info["observations"] == 1
    assert info["data_dir"] == str(data_dir.resolve())
    assert info["config_exists"] is True
    assert info["schema_version"] >= 1


def test_config_rejects_invalid_weights(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        """
[analysis.weights]
impact = 0.9
relevance = 0.9
confidence = 0.0
novelty = 0.0
effort = 0.0
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="sum to 1.0"):
        load_config(path)


def test_gitignore_keeps_data_and_config_out_of_git() -> None:
    root = Path(__file__).resolve().parents[1]
    text = (root / ".gitignore").read_text(encoding="utf-8")
    assert "data/" in text
    assert "*.db" in text
    assert "config.toml" in text
