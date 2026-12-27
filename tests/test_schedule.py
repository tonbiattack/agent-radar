"""Issue #10: single-run lock and scheduled-mode behavior."""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agent_radar.cli import app
from agent_radar.schedule import RunLock, RunLockedError


def _config_text(data_dir: Path, notes: Path) -> str:
    return f"""[general]
timezone = "UTC"
data_dir = "{data_dir.as_posix()}"
lock_ttl_seconds = 60

[collectors.local]
enabled = true
roots = [{{ path = "{notes.as_posix()}", sensitivity = "normal" }}]

[collectors.github]
enabled = false
"""


def test_run_lock_prevents_second_holder_and_releases(tmp_path: Path) -> None:
    path = tmp_path / "agent-radar.lock"
    with RunLock(path, ttl_seconds=60):
        assert path.exists()
        with pytest.raises(RunLockedError):
            with RunLock(path, ttl_seconds=60):
                pass
    assert not path.exists()


def test_run_lock_replaces_stale_lock(tmp_path: Path) -> None:
    path = tmp_path / "agent-radar.lock"
    first = RunLock(path, ttl_seconds=60)
    first.__enter__()
    try:
        old = time.time() - 120
        os.utime(path, (old, old))
        with RunLock(path, ttl_seconds=60) as second:
            assert json.loads(path.read_text(encoding="utf-8"))["token"] == second.token
        assert not path.exists()
    finally:
        first.__exit__(None, None, None)


def test_scheduled_scan_preserves_other_lock_owner(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "memo.md").write_text("# メモ\n毎回の手作業を自動化したい。\n", encoding="utf-8")
    config_path = tmp_path / "config.toml"
    config_path.write_text(_config_text(data_dir, notes), encoding="utf-8")
    lock_path = data_dir / "agent-radar.lock"
    lock_path.write_text(
        json.dumps({"pid": 12345, "started_at": "2026-01-15T12:00:00+00:00", "token": "other"}),
        encoding="utf-8",
    )
    runner = CliRunner()
    result = runner.invoke(
        app,
        ["--config", str(config_path), "scan", "--mock", "--scheduled", "--json"],
    )
    assert result.exit_code == 3
    assert "another run is already active" in result.output
    assert json.loads(lock_path.read_text(encoding="utf-8"))["token"] == "other"


def test_scheduled_scan_exits_2_on_partial_source_failure(tmp_path: Path, monkeypatch) -> None:
    data_dir = tmp_path / "data"
    missing = tmp_path / "missing-notes"
    config_path = tmp_path / "config.toml"
    config_path.write_text(_config_text(data_dir, missing), encoding="utf-8")

    def boom(self, *args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("agent_radar.service.LocalCollector.collect", boom)
    runner = CliRunner()
    result = runner.invoke(
        app,
        ["--config", str(config_path), "scan", "--mock", "--scheduled", "--json"],
    )
    assert result.exit_code == 2
    payload = json.loads(result.output)
    assert payload["source_status"]["local"]["ok"] is False


def test_scheduled_scan_succeeds_without_prompt(tmp_path: Path, monkeypatch) -> None:
    data_dir = tmp_path / "data"
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "memo.md").write_text("# メモ\n毎回の手作業を自動化したい。\n", encoding="utf-8")
    config_path = tmp_path / "config.toml"
    config_path.write_text(_config_text(data_dir, notes), encoding="utf-8")
    now = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
    monkeypatch.setattr("agent_radar.cli.utcnow", lambda: now)
    runner = CliRunner()
    result = runner.invoke(
        app,
        ["--config", str(config_path), "scan", "--mock", "--scheduled", "--json"],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["analyzer_status"] == "success"
