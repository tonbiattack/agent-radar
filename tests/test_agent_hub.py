"""Issue #20: local, versioned agent-hub contract with approval boundary."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from agent_radar.config import AppConfig
from agent_radar.integrations.agent_hub import (
    CONTRACT,
    AgentHubContractError,
    build_outbox_item,
    run_agent_hub_outbox,
    validate_outbox_item,
)
from agent_radar.models import (
    Category,
    Decision,
    Evidence,
    Observation,
    Opportunity,
    Status,
)
from agent_radar.ranking.service import apply_feedback
from agent_radar.storage import Database

NOW = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)


def _config(outbox: Path, **agent_hub: object) -> AppConfig:
    return AppConfig.model_validate(
        {
            "general": {"timezone": "UTC", "data_dir": str(outbox.parent / "data")},
            "integrations": {"agent_hub": {"enabled": True, "outbox_dir": str(outbox), **agent_hub}},
        }
    )


def _seed(
    db: Database,
    now: datetime,
    *,
    opportunity_id: str = "opp-one",
    title: str = "Python の手作業を自動化",
) -> tuple[Opportunity, str]:
    observation = Observation(
        id="",
        source_type="local",
        source_id=f"source-{opportunity_id}",
        source_uri="local:source",
        occurred_at=now,
        collected_at=now,
        content_hash=f"hash-{opportunity_id}",
        text_redacted=title,
    )
    observation_id, _ = db.upsert_observation(observation)
    opportunity = Opportunity(
        id=opportunity_id,
        category=Category.automation,
        title=title,
        problem="毎回の手作業に時間がかかる。",
        proposal="スクリプトで自動化する。",
        rationale="反復作業である。",
        next_action="候補を比較する。",
        evidence=[
            Evidence(
                observation_id=observation_id,
                locator="local:1",
                content_hash=f"hash-{opportunity_id}",
            )
        ],
        confidence=0.8,
        impact=0.8,
        relevance=0.8,
        effort=0.3,
        novelty=0.8,
        score=0.8,
        fingerprint=f"fp-{opportunity_id}",
        status=Status.new,
        created_at=now,
        updated_at=now,
    )
    db.insert_opportunity(opportunity)
    return opportunity, observation_id


def test_review_candidate_requires_hub_approval_and_has_no_execution(tmp_path: Path) -> None:
    database = Database(tmp_path / "agent-radar.db")
    try:
        opportunity, _ = _seed(database, NOW)
        item = build_outbox_item(database, _config(tmp_path / "outbox"), opportunity, NOW)
        assert item["contract"] == CONTRACT
        assert item["kind"] == "review_candidate"
        assert item["owner_approved_in_radar"] is False
        assert item["requires_agent_hub_approval"] is True
        assert item["execution_request"] is None
        assert item["idempotency_key"] == item["item_id"]
        validate_outbox_item(item)
    finally:
        database.close()


def test_accepted_opportunity_requires_radar_approval_and_redacts_payload(
    tmp_path: Path,
) -> None:
    database = Database(tmp_path / "agent-radar.db")
    try:
        opportunity, _ = _seed(database, NOW, title="Alice@example.com の Python 手作業")
        config = _config(tmp_path / "outbox")
        apply_feedback(database, config, opportunity.id, Decision.accepted, None, None, NOW)
        accepted = database.get_opportunity(opportunity.id)
        assert accepted is not None

        item = build_outbox_item(database, config, accepted, NOW)
        assert item["kind"] == "execution_request"
        assert item["owner_approved_in_radar"] is True
        assert item["requires_agent_hub_approval"] is True
        assert item["execution_request"]["requested"] is True
        assert item["execution_request"]["approved_in_radar"] is True
        assert item["source_approval"]["decision"] == "accepted"
        assert "Alice@example.com" not in json.dumps(item, ensure_ascii=False)
        assert "[REDACTED]" in item["title"]
        validate_outbox_item(item)
    finally:
        database.close()


def test_outbox_is_idempotent_and_bounded(tmp_path: Path) -> None:
    database = Database(tmp_path / "agent-radar.db")
    outbox = tmp_path / "outbox"
    try:
        _seed(database, NOW, opportunity_id="opp-one")
        _seed(
            database,
            NOW,
            opportunity_id="opp-two",
            title="Python の別の手作業を自動化",
        )
        config = _config(outbox, max_items=1)
        first = run_agent_hub_outbox(database, config, NOW)
        assert len(first.items_written) == 1
        assert first.items_skipped == 1
        assert len(list(outbox.glob("*.json"))) == 1

        second = run_agent_hub_outbox(database, config, NOW)
        assert second.items_written == []
        assert second.items_existing == first.items_written
        assert len(list(outbox.glob("*.json"))) == 1
        assert database.get_hub_outbox(first.items_written[0]) is not None
    finally:
        database.close()


def test_agent_hub_contract_rejects_bad_versions_approval_and_evidence(
    tmp_path: Path,
) -> None:
    database = Database(tmp_path / "agent-radar.db")
    try:
        opportunity, observation_id = _seed(database, NOW)
        with pytest.raises(AgentHubContractError, match="disabled"):
            run_agent_hub_outbox(
                database,
                _config(tmp_path / "outbox", enabled=False),
                NOW,
            )
        with pytest.raises(AgentHubContractError, match="contract_version"):
            build_outbox_item(
                database,
                _config(tmp_path / "outbox", contract_version="2"),
                opportunity,
                NOW,
            )

        item = build_outbox_item(database, _config(tmp_path / "outbox"), opportunity, NOW)
        tampered = dict(item)
        tampered["requires_agent_hub_approval"] = False
        with pytest.raises(AgentHubContractError, match="approval"):
            validate_outbox_item(tampered)

        database.deactivate_observations([observation_id])
        with pytest.raises(AgentHubContractError, match="evidence"):
            build_outbox_item(database, _config(tmp_path / "outbox"), opportunity, NOW)
    finally:
        database.close()
