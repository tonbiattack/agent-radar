"""Issue #17: ai-context-sync format compatibility and safe re-import."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from agent_radar.analysis.candidates import build_analysis_input
from agent_radar.analysis.exchange import PreparedEvidence, PreparedState
from agent_radar.analysis.validation import AnalysisValidationError, validate_result_data
from agent_radar.config import AppConfig
from agent_radar.models import Observation
from agent_radar.service import collect_sources, scan_mock
from agent_radar.storage import Database
from agent_radar.util import sha256_text

NOW = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)


def _config(*roots: Path) -> AppConfig:
    return AppConfig.model_validate(
        {
            "general": {"timezone": "UTC"},
            "collectors": {
                "local": {
                    "enabled": True,
                    "roots": [{"path": str(root), "sensitivity": "normal"} for root in roots],
                },
                "github": {"enabled": False},
            },
        }
    )


def _write_synced_root(root: Path) -> Path:
    (root / "conversations" / "muse").mkdir(parents=True)
    (root / "logs").mkdir()
    (root / "outputs").mkdir()
    (root / "AGENTS.md").write_text("# Agent operating guide\n", encoding="utf-8")
    (root / "logs" / "sync.md").write_text("# 同期ログ\n同期に成功した。\n", encoding="utf-8")
    (root / "outputs" / "digest.md").write_text(
        "# agent-radar digest (2026-01-15)\n生成済みダイジェスト。\n", encoding="utf-8"
    )
    note = root / "conversations" / "muse" / "2026-01-15-chat.md"
    note.write_text(
        "---\n"
        "title: 手作業の相談\n"
        "source: muse\n"
        "doc_id: doc-123\n"
        "drive_modified: 2026-01-14T10:00:00Z\n"
        "created: 2026-01-10T09:00:00Z\n"
        "format: ai-context/1\n"
        "kind: conversation\n"
        "---\n\n"
        "# 相談\n"
        "毎回の手作業を自動化したい。\n",
        encoding="utf-8",
    )
    (root / "conversations" / "muse" / "2026-01-16-digest.md").write_text(
        "# agent-radar digest (2026-01-16)\n生成済み。\n", encoding="utf-8"
    )
    return note


def test_synced_root_imports_front_matter_and_skips_generated_files(tmp_path: Path) -> None:
    root = tmp_path / "ai-context"
    note = _write_synced_root(root)
    database = Database(tmp_path / "agent-radar.db")
    try:
        outcome = collect_sources(database, _config(root), NOW)
        assert outcome.source_status["local"]["ok"] is True
        observations = database.list_observations(active_only=True)
        assert len(observations) == 1
        observation = observations[0]
        assert observation.source_uri == "ai-context:muse/doc-123"
        assert observation.occurred_at == datetime(2026, 1, 10, 9, 0, tzinfo=UTC)
        assert observation.metadata["source"] == "muse"
        assert observation.metadata["doc_id"] == "doc-123"
        assert observation.metadata["source_format"] == "ai-context/1"
        assert observation.metadata["format"] == "markdown"
        assert observation.metadata["drive_modified"] == "2026-01-14T10:00:00Z"
        assert observation.metadata["path"] == note.relative_to(root).as_posix()

        # Re-importing the same synced tree must not add observations or groups.
        second = collect_sources(database, _config(root), NOW)
        assert second.observation_count == 0
        assert len(database.list_observations(active_only=True)) == 1
        assert database.duplicate_observation_groups() == []

        note.write_text(
            "---\n"
            "source: muse\n"
            "doc_id: doc-123\n"
            "format: ai-context/1\n"
            "---\n\n"
            "# 相談\n"
            "毎回の手作業を自動化したい。更新した内容。\n",
            encoding="utf-8",
        )
        third = collect_sources(database, _config(root), NOW)
        assert third.observation_count == 1
        updated = database.list_observations(active_only=True)
        assert len(updated) == 1
        assert "更新した内容" in updated[0].text_redacted

        note.unlink()
        collect_sources(database, _config(root), NOW)
        assert database.list_observations(active_only=True) == []
    finally:
        database.close()


def test_same_content_across_ai_sources_is_reported_as_duplicate(tmp_path: Path) -> None:
    root = tmp_path / "ai-context"
    (root / "conversations" / "muse").mkdir(parents=True)
    (root / "conversations" / "chatgpt").mkdir(parents=True)
    body = "# 共有メモ\n同じ相談内容を二つのAIで保持している。\n"
    (root / "conversations" / "muse" / "note.md").write_text(body, encoding="utf-8")
    (root / "conversations" / "chatgpt" / "note.md").write_text(body, encoding="utf-8")
    database = Database(tmp_path / "agent-radar.db")
    try:
        outcome = collect_sources(database, _config(root), NOW)
        assert outcome.source_status["local"]["duplicate_groups"] == 1
        groups = database.duplicate_observation_groups()
        assert len(groups) == 1
        assert len(groups[0]) == 2
        assert len({item.source_uri for item in groups[0]}) == 2
        analysis_input = build_analysis_input(database, _config(root), NOW)
        assert len(analysis_input.candidates) == 1
        assert any("duplicate observation content" in warning for warning in analysis_input.warnings)
        outcome = scan_mock(database, _config(root), NOW)
        assert outcome.analyzer_status == "success"
        assert database.count("opportunities") == 0
    finally:
        database.close()


def test_front_matter_without_doc_id_uses_relative_path_in_source_uri(tmp_path: Path) -> None:
    root = tmp_path / "ai-context"
    (root / "conversations" / "muse").mkdir(parents=True)
    (root / "AGENTS.md").write_text("# Agent operating guide\n", encoding="utf-8")
    note = root / "conversations" / "muse" / "2026-01-15-chat.md"
    note.write_text(
        "---\n"
        "title: 会話\n"
        "source: muse\n"
        "format: ai-context/1\n"
        "kind: conversation\n"
        "---\n\n"
        "# 相談\n"
        "毎回の手作業を自動化したい。\n",
        encoding="utf-8",
    )
    database = Database(tmp_path / "agent-radar.db")
    try:
        collect_sources(database, _config(root), NOW)
        observations = database.list_observations(active_only=True)
        assert len(observations) == 1
        assert observations[0].source_uri == "ai-context:muse/conversations/muse/2026-01-15-chat.md"
        assert observations[0].metadata["path"] == note.relative_to(root).as_posix()
    finally:
        database.close()


def test_duplicate_content_cannot_be_two_evidence_for_automation(tmp_path: Path) -> None:
    database = Database(tmp_path / "agent-radar.db")
    content_hash = sha256_text("同じメモ内容")
    try:
        observation_ids: list[str] = []
        for source_id in ("muse/a", "chatgpt/b"):
            observation_id, _ = database.upsert_observation(
                Observation(
                    id=f"placeholder-{source_id}",
                    source_type="local",
                    source_id=source_id,
                    source_uri=f"ai-context:{source_id}",
                    collected_at=NOW,
                    content_hash=content_hash,
                    text_redacted="同じメモ内容",
                    metadata={"locator": f"local:{source_id}"},
                    active=True,
                )
            )
            observation_ids.append(observation_id)
        prepared = PreparedState(
            input_id="in_duplicate",
            prepared_at="2026-01-15T12:00:00+00:00",
            evidence={
                observation_ids[0]: PreparedEvidence(content_hash=content_hash, locator="local:muse/a"),
                observation_ids[1]: PreparedEvidence(content_hash=content_hash, locator="local:chatgpt/b"),
            },
        )
        result = {
            "schema_version": "1",
            "input_id": prepared.input_id,
            "prepared_at": prepared.prepared_at,
            "analyzer": "test",
            "opportunities": [
                {
                    "category": "automation",
                    "title": "同じ内容の自動化",
                    "problem": "同じ内容を二つのAIが持っている。",
                    "proposal": "重複をまとめる。",
                    "rationale": "二つの会話に同じ内容がある。",
                    "next_action": "重複を確認する。",
                    "evidence_ids": observation_ids,
                    "confidence": 0.5,
                    "impact": 0.5,
                    "relevance": 0.5,
                    "effort": 0.5,
                    "novelty": 0.5,
                }
            ],
        }
        with pytest.raises(AnalysisValidationError, match="distinct evidence contents"):
            validate_result_data(result, prepared, database, None)
    finally:
        database.close()
