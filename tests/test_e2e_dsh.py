"""Issue #16: local end-to-end scan through a fake DSH headless process."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from typer.testing import CliRunner

from agent_radar.cli import app


def test_scan_external_dsh_adapter_end_to_end(tmp_path: Path, monkeypatch) -> None:
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "a.md").write_text("# メモ\n毎回の手作業を自動化したい。\n", encoding="utf-8")
    (notes / "b.md").write_text("# メモ\n手作業の自動化が面倒。\n", encoding="utf-8")
    fake_dsh = tmp_path / "fake_dsh.py"
    fake_dsh.write_text(
        "import json, sys\n"
        "raw = sys.stdin.read()\n"
        "data = json.loads(raw[raw.rfind('Input data:') + len('Input data:'):])\n"
        "observations = data.get('observations', [])\n"
        "opportunities = []\n"
        "if len(observations) >= 2:\n"
        "    opportunities.append({\n"
        "        'category': 'automation',\n"
        "        'title': '毎回の手作業を自動化する',\n"
        "        'problem': '毎回の手作業に時間がかかる。',\n"
        "        'proposal': 'スクリプトを用意して自動化する。',\n"
        "        'rationale': '同じ作業が繰り返されている。',\n"
        "        'next_action': '候補のスクリプトを比較する。',\n"
        "        'evidence_ids': [item['id'] for item in observations[:2]],\n"
        "        'confidence': 0.8, 'impact': 0.8, 'relevance': 0.8,\n"
        "        'effort': 0.3, 'novelty': 0.8,\n"
        "    })\n"
        "result = {\n"
        "    'schema_version': '1',\n"
        "    'input_id': data['input_id'],\n"
        "    'prepared_at': data['prepared_at'],\n"
        "    'analyzer': 'fake-dsh',\n"
        "    'opportunities': opportunities,\n"
        "}\n"
        "print(json.dumps({'type': 'status', 'status': 'running'}))\n"
        "print(json.dumps({\n"
        "    'type': 'final',\n"
        "    'sessionId': 'fake',\n"
        "    'reason': {'kind': 'completed'},\n"
        "    'text': json.dumps(result),\n"
        "}))\n",
        encoding="utf-8",
    )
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

[analysis.external]
enabled = true
adapter = "dsh"
command = ["{Path(sys.executable).as_posix()}", "{fake_dsh.as_posix()}"]
""",
        encoding="utf-8",
    )
    now = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
    monkeypatch.setattr("agent_radar.cli.utcnow", lambda: now)
    runner = CliRunner()

    result = runner.invoke(
        app,
        ["--config", str(config_path), "scan", "--external", "--yes", "--json"],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["analyzer_status"] == "success"
    assert payload["observation_count"] == 2
    assert payload["stats"]["created"] == 1

    listing = runner.invoke(app, ["--config", str(config_path), "list", "--json"])
    assert listing.exit_code == 0, listing.output
    opportunities = json.loads(listing.output)
    assert len(opportunities) == 1
    assert opportunities[0]["title"] == "毎回の手作業を自動化する"
