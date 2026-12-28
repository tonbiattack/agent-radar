"""Issue #1 and #8: CLI commands and purge behavior."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from typer.testing import CliRunner

from agent_radar import cli
from agent_radar.cli import app
from agent_radar.models import Status
from agent_radar.service import dump_json
from agent_radar.storage import Database


def _write_config(tmp_path: Path, notes: Path) -> tuple[Path, Path]:
    data_dir = tmp_path / "data"
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        f"""[general]
timezone = "UTC"
data_dir = "{data_dir.as_posix()}"

[collectors.local]
enabled = true
roots = [{{ path = "{notes.as_posix()}", sensitivity = "normal" }}]

[collectors.github]
enabled = false
""",
        encoding="utf-8",
    )
    return config_path, data_dir


def _notes(tmp_path: Path) -> Path:
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "a.md").write_text("# メモ\n毎回の手作業を自動化したい。\n", encoding="utf-8")
    (notes / "b.md").write_text("# メモ\n手作業の自動化が面倒。\n", encoding="utf-8")
    return notes


def test_cli_scan_digest_feedback_handoff_and_purge(tmp_path: Path, monkeypatch) -> None:
    notes = _notes(tmp_path)
    config_path, data_dir = _write_config(tmp_path, notes)
    now = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
    monkeypatch.setattr("agent_radar.cli.utcnow", lambda: now)
    runner = CliRunner()
    global_options = ["--config", str(config_path)]

    result = runner.invoke(app, [*global_options, "scan", "--mock"])
    assert result.exit_code == 0, result.output
    assert "scan: analyzer=success" in result.output
    assert "created=1" in result.output

    result = runner.invoke(app, [*global_options, "list", "--json"])
    assert result.exit_code == 0, result.output
    items = json.loads(result.output)
    assert len(items) == 1
    opportunity_id = items[0]["id"]

    result = runner.invoke(app, [*global_options, "show", opportunity_id, "--json"])
    assert result.exit_code == 0, result.output
    detail = json.loads(result.output)
    assert detail["evidence_valid"] is True
    assert len(detail["evidence"]) == 2

    digest_path = tmp_path / "digest.json"
    result = runner.invoke(
        app,
        [*global_options, "digest", "--format", "json", "--out", str(digest_path)],
    )
    assert result.exit_code == 0, result.output
    digest = json.loads(digest_path.read_text(encoding="utf-8"))
    assert len(digest["opportunities"]) == 1
    assert digest["opportunities"][0]["id"] == opportunity_id

    result = runner.invoke(app, [*global_options, "digest"])
    assert result.exit_code == 0, result.output
    assert "新規の有益な提案なし" in result.output

    result = runner.invoke(
        app,
        [
            *global_options,
            "feedback",
            opportunity_id,
            "--decision",
            "accepted",
            "--reason",
            "連絡先 alice@example.com",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "-> accepted" in result.output
    database = Database(data_dir / "agent-radar.db")
    try:
        stored = database.get_opportunity(opportunity_id)
        assert stored is not None
        assert stored.status == Status.accepted
        feedback = database.list_feedback(opportunity_id)
        assert len(feedback) == 1
        assert feedback[0].reason is not None
        assert "alice@example.com" not in feedback[0].reason
    finally:
        database.close()

    handoff_path = tmp_path / "handoff.md"
    result = runner.invoke(
        app,
        [*global_options, "handoff", opportunity_id, "--out", str(handoff_path)],
    )
    assert result.exit_code == 0, result.output
    assert "Handoff:" in handoff_path.read_text(encoding="utf-8")

    result = runner.invoke(app, [*global_options, "purge", "--all", "--dry-run", "--json"])
    assert result.exit_code == 0, result.output
    dry_run = json.loads(result.output)
    assert dry_run["dry_run"] is True
    assert dry_run["counts"]["opportunities"] == 1

    result = runner.invoke(app, [*global_options, "purge", "--all", "--yes", "--json"])
    assert result.exit_code == 0, result.output
    purged = json.loads(result.output)
    assert purged["dry_run"] is False
    assert purged["counts"]["observations"] == 2

    result = runner.invoke(app, [*global_options, "list", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == []


def test_cli_records_and_lists_delivery_history(tmp_path: Path, monkeypatch) -> None:
    notes = _notes(tmp_path)
    config_path, _data_dir = _write_config(tmp_path, notes)
    now = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
    monkeypatch.setattr("agent_radar.cli.utcnow", lambda: now)
    runner = CliRunner()
    global_options = ["--config", str(config_path)]

    assert runner.invoke(app, [*global_options, "scan", "--mock"]).exit_code == 0
    opportunity_id = json.loads(runner.invoke(app, [*global_options, "list", "--json"]).output)[0]["id"]
    digest_path = tmp_path / "digest.json"
    assert (
        runner.invoke(
            app,
            [*global_options, "digest", "--format", "json", "--out", str(digest_path)],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            app,
            [*global_options, "feedback", opportunity_id, "--decision", "accepted"],
        ).exit_code
        == 0
    )
    handoff_path = tmp_path / "handoff.md"
    assert (
        runner.invoke(
            app,
            [*global_options, "handoff", opportunity_id, "--out", str(handoff_path)],
        ).exit_code
        == 0
    )

    result = runner.invoke(app, [*global_options, "deliveries", "--json"])
    assert result.exit_code == 0, result.output
    exports = json.loads(result.output)
    assert len(exports) == 2
    assert {item["delivery_channel"] for item in exports} == {"handoff", "digest:json"}

    result = runner.invoke(app, [*global_options, "deliveries", "--channel", "handoff", "--json"])
    assert result.exit_code == 0, result.output
    filtered = json.loads(result.output)
    assert len(filtered) == 1
    assert filtered[0]["opportunity_ids"] == [opportunity_id]


def test_cli_rejects_unknown_feedback_decision(tmp_path: Path, monkeypatch) -> None:
    notes = _notes(tmp_path)
    config_path, _data_dir = _write_config(tmp_path, notes)
    now = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
    monkeypatch.setattr("agent_radar.cli.utcnow", lambda: now)
    runner = CliRunner()
    global_options = ["--config", str(config_path)]
    result = runner.invoke(app, [*global_options, "scan", "--mock"])
    assert result.exit_code == 0, result.output
    result = runner.invoke(app, [*global_options, "list", "--json"])
    opportunity_id = json.loads(result.output)[0]["id"]

    result = runner.invoke(
        app,
        [*global_options, "feedback", opportunity_id, "--decision", "invalid"],
    )
    assert result.exit_code == 1
    assert "unknown decision" in result.output


def test_cli_health_reports_review_and_partial_failure(tmp_path: Path, monkeypatch) -> None:
    from datetime import timedelta

    from agent_radar.config import load_config
    from agent_radar.service import record_run

    notes = _notes(tmp_path)
    config_path, data_dir = _write_config(tmp_path, notes)
    now = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
    monkeypatch.setattr("agent_radar.cli.utcnow", lambda: now)
    runner = CliRunner()
    global_options = ["--config", str(config_path)]

    assert runner.invoke(app, [*global_options, "scan", "--mock"]).exit_code == 0
    result = runner.invoke(app, [*global_options, "health", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["status"] == "ok"
    assert payload["latest_scan_partial"] is False
    assert payload["latest_successful_scan"] is not None
    assert payload["unreviewed_opportunities"] == 1

    database = Database(data_dir / "agent-radar.db")
    try:
        config, _ = load_config(config_path)
        record_run(
            database,
            config,
            started_at=now,
            ended_at=now + timedelta(hours=1),
            source_status={"local": {"ok": False, "error": "failed"}},
            analyzer_status="success",
        )
    finally:
        database.close()

    result = runner.invoke(app, [*global_options, "health", "--json"])
    assert result.exit_code == 1, result.output
    degraded = json.loads(result.output)
    assert degraded["status"] == "degraded"
    assert degraded["latest_scan_partial"] is True
    assert degraded["latest_successful_scan"] is not None

    database = Database(data_dir / "agent-radar.db")
    try:
        config, _ = load_config(config_path)
        record_run(
            database,
            config,
            started_at=now,
            ended_at=now + timedelta(hours=2),
            source_status={"local": {"ok": True, "errors": []}},
            analyzer_status="failed",
            warning_count=1,
        )
    finally:
        database.close()

    result = runner.invoke(app, [*global_options, "health", "--json"])
    assert result.exit_code == 1, result.output
    failed = json.loads(result.output)
    assert failed["status"] == "degraded"
    assert failed["latest_scan_status"] == "failed"
    assert failed["latest_scan_partial"] is True
    assert failed["latest_successful_scan"] is not None


def test_cli_agent_hub_outbox_is_idempotent(tmp_path: Path, monkeypatch) -> None:
    notes = _notes(tmp_path)
    data_dir = tmp_path / "data"
    outbox = tmp_path / "outbox"
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        f"""[general]
timezone = "UTC"
data_dir = "{data_dir.as_posix()}"

[collectors.local]
enabled = true
roots = [{{ path = "{notes.as_posix()}", sensitivity = "normal" }}]

[collectors.github]
enabled = false

[integrations.agent_hub]
enabled = true
outbox_dir = "{outbox.as_posix()}"
""",
        encoding="utf-8",
    )
    now = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
    monkeypatch.setattr("agent_radar.cli.utcnow", lambda: now)
    runner = CliRunner()
    global_options = ["--config", str(config_path)]

    assert runner.invoke(app, [*global_options, "scan", "--mock"]).exit_code == 0
    result = runner.invoke(app, [*global_options, "agent-hub", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["written"] == 1
    assert len(list(outbox.glob("*.json"))) == 1

    second = runner.invoke(app, [*global_options, "agent-hub", "--json"])
    assert second.exit_code == 0, second.output
    second_payload = json.loads(second.output)
    assert second_payload["written"] == 0
    assert second_payload["existing"] == 1
    assert len(list(outbox.glob("*.json"))) == 1


def test_dump_json_escapes_non_ascii_for_narrow_consoles() -> None:
    dumped = dump_json({"emoji": "🔀", "text": "日本語"})
    assert dumped.isascii()
    assert json.loads(dumped) == {"emoji": "🔀", "text": "日本語"}


def test_configure_output_replaces_unencodable_characters(monkeypatch) -> None:
    class FakeStream:
        errors: str | None = None

        def reconfigure(self, **kwargs: object) -> None:
            self.errors = str(kwargs["errors"])

    out = FakeStream()
    err = FakeStream()
    monkeypatch.setattr(cli.sys, "stdout", out)
    monkeypatch.setattr(cli.sys, "stderr", err)

    cli._configure_output()

    assert out.errors == "replace"
    assert err.errors == "replace"
