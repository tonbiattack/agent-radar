"""Issue #19: opt-in, bounded, privacy-preserving automatic OSS research."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from agent_radar.auto_research import (
    build_search_query,
    research_today_count,
    run_auto_research,
)
from agent_radar.config import AppConfig
from agent_radar.models import (
    Category,
    Evidence,
    Observation,
    Opportunity,
    Status,
)
from agent_radar.oss import OSSSearchOutcome
from agent_radar.storage import Database

NOW = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)


def _config(**auto: object) -> AppConfig:
    return AppConfig.model_validate(
        {
            "general": {"timezone": "UTC"},
            "analysis": {"auto_research": auto},
        }
    )


def _seed(
    db: Database,
    now: datetime,
    opportunity_id: str,
    *,
    title: str = "Python の手作業を自動化したい",
    score: float = 0.8,
) -> None:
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
    db.insert_opportunity(
        Opportunity(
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
            score=score,
            fingerprint=f"fp-{opportunity_id}",
            status=Status.new,
            created_at=now,
            updated_at=now,
        )
    )


def test_build_search_query_uses_only_generic_terms() -> None:
    config = _config()
    opportunity = Opportunity(
        id="opp",
        category=Category.automation,
        title="Python の手作業を Alice@example.com が自動化したい",
        problem="private",
        proposal="private",
        rationale="private",
        next_action="private",
        confidence=0.8,
        impact=0.8,
        relevance=0.8,
        effort=0.3,
        novelty=0.8,
        score=0.8,
        fingerprint="fp",
        status=Status.new,
        created_at=NOW,
        updated_at=NOW,
    )
    # Emails are redacted before the query is built, and only generic terms
    # are carried into the public search.
    assert build_search_query(opportunity, config) == "automation python 自動化 手作業"

    sensitive = opportunity.model_copy(update={"title": "C:\\private\\notes の Python を自動化"})
    assert build_search_query(sensitive, config) == ""

    no_term = opportunity.model_copy(update={"title": "個人的な相談を整理"})
    assert build_search_query(no_term, config) == ""


def test_auto_research_is_disabled_by_default(tmp_path: Path) -> None:
    database = Database(tmp_path / "agent-radar.db")
    calls: list[str] = []

    def fake_search(db, config, query, now, **kwargs):
        calls.append(query)
        return OSSSearchOutcome(query=query, candidates=[], report="")

    try:
        outcome = run_auto_research(database, _config(), NOW, search=fake_search)
        assert outcome.triggered is False
        assert outcome.reason == "disabled"
        assert calls == []
        assert research_today_count(database, _config(), NOW) == 0
    finally:
        database.close()


def test_auto_research_runs_once_per_day_and_caches_query(tmp_path: Path) -> None:
    database = Database(tmp_path / "agent-radar.db")
    calls: list[tuple[str, dict]] = []

    def fake_search(db, config, query, now, **kwargs):
        calls.append((query, kwargs))
        return OSSSearchOutcome(
            query=query,
            candidates=[],
            report="検索結果",
            opportunity_id="opp-result",
        )

    try:
        _seed(database, NOW, "opp-one")
        _seed(database, NOW, "opp-two", score=0.7)
        config = _config(
            enabled=True,
            categories=["automation"],
            daily_limit=3,
            per_scan_limit=2,
            cache_days=7,
        )

        first = run_auto_research(database, config, NOW, search=fake_search)
        assert first.triggered is True
        assert first.reason == "searched"
        assert first.source_opportunity_id == "opp-one"
        assert first.opportunity_id == "opp-result"
        assert first.query == "automation python 自動化 手作業"
        assert first.daily_count == 1
        assert len(calls) == 1
        assert calls[0][1]["source_opportunity_id"] == "opp-one"
        assert calls[0][1]["limit"] == 2
        assert research_today_count(database, config, NOW) == 1

        second = run_auto_research(database, config, NOW, search=fake_search)
        assert second.triggered is False
        assert second.reason == "cached"
        assert second.source_opportunity_id == "opp-two"
        assert second.daily_count == 1
        assert len(calls) == 1

        limited = _config(
            enabled=True,
            categories=["automation"],
            daily_limit=1,
            per_scan_limit=2,
        )
        third = run_auto_research(database, limited, NOW, search=fake_search)
        assert third.reason == "daily_limit"
        assert third.daily_count == 1
        assert len(calls) == 1
    finally:
        database.close()
