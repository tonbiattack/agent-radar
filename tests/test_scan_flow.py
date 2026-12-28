from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from agent_radar.analysis.mock import mock_analyze
from agent_radar.analysis.validation import AnalysisValidationError
from agent_radar.collectors.github import GitHubCollector
from agent_radar.collectors.local import LocalCollector
from agent_radar.config import AppConfig
from agent_radar.models import Category, Decision, Opportunity, Status
from agent_radar.output.digest import render_json
from agent_radar.ranking.service import apply_feedback
from agent_radar.service import (
    analyze_import,
    prepare_analysis,
    purge_data,
    run_digest,
    run_handoff,
    scan_mock,
)
from agent_radar.storage import Database


def _write_notes(notes_dir: Path) -> None:
    (notes_dir / "automation.md").write_text(
        "# 自動化\n\n毎回、請求書を手作業で集計している。連絡先 test@example.com\n",
        encoding="utf-8",
    )
    (notes_dir / "memo.md").write_text(
        "# 自動化\n\n毎回、経費を手作業で処理している。\n",
        encoding="utf-8",
    )


def test_mock_scan_creates_redacted_evidence_backed_opportunity(
    db: Database,
    config: AppConfig,
    notes_dir: Path,
    now: datetime,
) -> None:
    _write_notes(notes_dir)

    outcome = scan_mock(db, config, now, collectors=[LocalCollector()])

    assert outcome.analyzer_status == "success"
    assert outcome.observation_count == 2
    observations = db.list_observations()
    assert len(observations) == 2
    assert all("test@example.com" not in item.text_redacted for item in observations)
    assert any("[REDACTED]" in item.text_redacted for item in observations)

    opportunities = db.list_opportunities()
    assert len(opportunities) == 1
    opportunity = opportunities[0]
    assert opportunity.status == Status.new
    assert len(opportunity.evidence) >= 2
    assert opportunity.score >= config.analysis.min_score

    second = scan_mock(
        db,
        config,
        now.replace(hour=13),
        collectors=[LocalCollector()],
    )
    assert second.analyzer_status == "success"
    assert db.count("opportunities") == 1


def test_mock_scan_combines_local_and_github_evidence(
    db: Database,
    tmp_path: Path,
    now: datetime,
    monkeypatch,
) -> None:
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "a.md").write_text("# 自動化\n毎回、手作業で集計している。\n", encoding="utf-8")
    monkeypatch.setenv("TEST_GITHUB_TOKEN", "secret-token")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/owner/repo":
            return httpx.Response(
                200,
                json={
                    "full_name": "owner/repo",
                    "description": "Automation examples",
                    "topics": ["automation"],
                    "html_url": "https://github.com/owner/repo",
                    "updated_at": "2026-01-10T00:00:00Z",
                },
            )
        if request.url.path == "/repos/owner/repo/issues":
            return httpx.Response(
                200,
                json=[
                    {
                        "number": 1,
                        "title": "毎回の手作業を自動化する",
                        "body": "集計を毎回手作業で行っている。",
                        "state": "open",
                        "labels": [{"name": "automation"}],
                        "updated_at": "2026-01-11T00:00:00Z",
                        "created_at": "2026-01-01T00:00:00Z",
                    }
                ],
            )
        raise AssertionError(f"unexpected path: {request.url.path}")

    config = AppConfig.model_validate(
        {
            "general": {"timezone": "UTC"},
            "collectors": {
                "local": {
                    "enabled": True,
                    "roots": [{"path": str(notes), "sensitivity": "normal"}],
                },
                "github": {
                    "enabled": True,
                    "repos": ["owner/repo"],
                    "token_env": "TEST_GITHUB_TOKEN",
                    "per_page": 100,
                    "max_pages": 1,
                    "max_retries": 0,
                },
            },
        }
    )
    collectors = [
        LocalCollector(),
        GitHubCollector(transport=httpx.MockTransport(handler)),
    ]

    outcome = scan_mock(db, config, now, collectors=collectors)

    assert outcome.analyzer_status == "success"
    opportunities = db.list_opportunities()
    assert len(opportunities) == 1
    source_types = {
        db.get_observation(evidence.observation_id).source_type for evidence in opportunities[0].evidence
    }
    assert source_types == {"local", "github"}


def test_analysis_import_rejects_mismatched_input(
    db: Database,
    config: AppConfig,
    notes_dir: Path,
    now: datetime,
    tmp_path: Path,
) -> None:
    _write_notes(notes_dir)
    analysis_input, _state = prepare_analysis(db, config, now)
    payload = mock_analyze(analysis_input).model_dump(mode="json")
    payload["input_id"] = "wrong-input"
    path = tmp_path / "result.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(AnalysisValidationError):
        analyze_import(db, config, path, now)

    assert db.count("opportunities") == 0
    latest = db.latest_scan_run()
    assert latest is not None
    assert latest.analyzer_status == "failed"


def test_feedback_handoff_and_digest_lifecycle(
    db: Database,
    config: AppConfig,
    notes_dir: Path,
    now: datetime,
) -> None:
    _write_notes(notes_dir)
    outcome = scan_mock(db, config, now, collectors=[LocalCollector()])
    assert outcome.analyzer_status == "success"
    opportunity = db.list_opportunities()[0]

    digest = run_digest(db, config, now, "markdown")
    assert not digest.empty
    assert opportunity.title in digest.text

    apply_feedback(
        db,
        config,
        opportunity.id,
        Decision.accepted,
        "実装する",
        None,
        now,
    )
    assert db.get_opportunity(opportunity.id).status == Status.accepted

    handoff, length = run_handoff(db, opportunity.id, now)
    assert length == len(handoff)
    assert opportunity.title in handoff
    assert opportunity.evidence[0].locator in handoff


def test_retention_purge_invalidates_opportunities(
    db: Database,
    config: AppConfig,
    notes_dir: Path,
    now: datetime,
) -> None:
    _write_notes(notes_dir)
    outcome = scan_mock(db, config, now, collectors=[LocalCollector()])
    assert outcome.analyzer_status == "success"
    assert db.count("opportunities") == 1

    later = now.replace(year=2027)
    result = purge_data(db, config, later, all_data=False)

    assert result["observations_deleted"] == 2
    assert db.count("observations") == 0
    assert db.list_opportunities()[0].status == Status.invalidated


def test_digest_json_escapes_non_ascii_for_narrow_consoles(config: AppConfig, now: datetime) -> None:
    opportunity = Opportunity(
        id="opp_test",
        category=Category.automation,
        title="日本語の提案",
        problem="問題",
        proposal="提案",
        rationale="理由",
        next_action="次",
        confidence=0.8,
        impact=0.7,
        relevance=0.6,
        effort=0.3,
        novelty=0.4,
        score=50.0,
        fingerprint="fp",
        status=Status.new,
        created_at=now,
        updated_at=now,
    )
    text = render_json([opportunity], config, now)
    assert text.isascii()
    payload = json.loads(text)
    assert payload["opportunities"][0]["title"] == "日本語の提案"
