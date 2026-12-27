"""Application services used by the CLI and tests."""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .analysis.candidates import build_analysis_input
from .analysis.exchange import (
    AnalysisInput,
    PreparedState,
    advance_watermark,
    load_prepared_state,
    save_prepared_state,
)
from .analysis.external import run_external_analyzer
from .analysis.mock import mock_analyze
from .analysis.validation import (
    AnalysisValidationError,
    ValidatedProposal,
    load_result_file,
    validate_result_data,
)
from .auto_research import AutoResearchOutcome, research_today_count, run_auto_research
from .collectors.base import Collector
from .collectors.github import GitHubCollector
from .collectors.local import LocalCollector
from .config import AppConfig, config_version, resolve_data_dir
from .integrations.agent_hub import resolve_outbox_dir
from .models import ScanRun, Status
from .output.digest import DigestResult, build_digest, record_digest_delivery
from .output.handoff import HandoffError, build_handoff
from .ranking.service import (
    ApplyStats,
    apply_proposals,
    apply_time_transitions,
    revalidate_opportunities,
)
from .schedule import lock_status, next_daily_run
from .storage import Database
from .util import to_iso


@dataclass
class CollectionOutcome:
    started_at: datetime
    ended_at: datetime
    source_status: dict[str, Any] = field(default_factory=dict)
    observation_count: int = 0
    warning_count: int = 0

    @property
    def errors(self) -> list[str]:
        result: list[str] = []
        for status in self.source_status.values():
            result.extend(status.get("errors", []))
        return result


@dataclass
class ScanOutcome:
    run: ScanRun
    source_status: dict[str, Any]
    observation_count: int
    analyzer_status: str
    stats: ApplyStats | None = None
    error: str | None = None
    preview: str | None = None

    @property
    def partial_failure(self) -> bool:
        if self.analyzer_status != "success":
            return True
        return any(not status.get("ok", False) for status in self.source_status.values())


def new_run_id() -> str:
    return "run_" + uuid.uuid4().hex[:16]


def _attach_auto_research(
    db: Database,
    config: AppConfig,
    now: datetime,
    source_status: dict[str, Any],
    warning_count: int,
) -> int:
    """Attach opt-in OSS research status to a successful scan."""
    if not config.analysis.auto_research.enabled:
        return warning_count
    try:
        result = run_auto_research(db, config, now)
    except Exception as exc:  # research must never hide a successful analysis
        result = AutoResearchOutcome(
            triggered=True,
            reason="search_failed",
            error=f"{type(exc).__name__}: {exc}",
        )
    errors = [result.error] if result.error else []
    source_status["auto_research"] = {
        "ok": not errors,
        "triggered": result.triggered,
        "reason": result.reason,
        "source_opportunity_id": result.source_opportunity_id,
        "query": result.query,
        "opportunity_id": result.opportunity_id,
        "daily_count": result.daily_count,
        "warnings": [],
        "errors": errors,
    }
    if errors:
        warning_count += 1
    return warning_count


def database_path(config: AppConfig) -> Path:
    return resolve_data_dir(config) / "agent-radar.db"


def open_database(config: AppConfig) -> Database:
    data_dir = resolve_data_dir(config)
    data_dir.mkdir(parents=True, exist_ok=True)
    return Database(data_dir / "agent-radar.db")


def collect_sources(
    db: Database,
    config: AppConfig,
    now: datetime,
    collectors: list[Collector] | None = None,
) -> CollectionOutcome:
    if collectors is None:
        collectors = []
        if config.collectors.local.enabled:
            collectors.append(LocalCollector())
        if config.collectors.github.enabled:
            collectors.append(GitHubCollector())
    outcome = CollectionOutcome(started_at=now, ended_at=now)
    for collector in collectors:
        source_type = collector.source_type
        try:
            batch = collector.collect(db.get_checkpoints(source_type), config, now)
        except Exception as exc:  # keep other sources running
            outcome.source_status[source_type] = {
                "ok": False,
                "observations": 0,
                "warnings": [],
                "errors": [f"{type(exc).__name__}: collector failed"],
            }
            outcome.warning_count += 1
            continue
        observations_changed = 0
        warnings: list[str] = list(batch.warnings)
        for chunk in batch.chunks:
            for observation in chunk.observations:
                _, changed = db.upsert_observation(observation)
                if changed:
                    observations_changed += 1
            if chunk.deactivate_ids:
                db.deactivate_observations(chunk.deactivate_ids)
            if chunk.cursor_key and chunk.cursor is not None:
                db.set_checkpoint(source_type, chunk.cursor_key, chunk.cursor, now)
            warnings.extend(chunk.warnings)
        errors = list(batch.errors)
        status: dict[str, Any] = {
            "ok": not errors,
            "observations": observations_changed,
            "warnings": warnings,
            "errors": errors,
        }
        if source_type == "local":
            status["duplicate_groups"] = len(db.duplicate_observation_groups(source_type="local"))
        outcome.source_status[source_type] = status
        outcome.observation_count += observations_changed
        outcome.warning_count += len(warnings) + len(errors)
    return outcome


def record_run(
    db: Database,
    config: AppConfig,
    *,
    started_at: datetime,
    ended_at: datetime,
    source_status: dict[str, Any] | None = None,
    observation_count: int = 0,
    analyzer_status: str,
    warning_count: int = 0,
    run_id: str | None = None,
) -> ScanRun:
    run = ScanRun(
        id=run_id or new_run_id(),
        started_at=started_at,
        ended_at=ended_at,
        source_status=source_status or {},
        observation_count=observation_count,
        analyzer_status=analyzer_status,
        warning_count=warning_count,
        config_version=config_version(config),
        prompt_version=config.analysis.prompt_version,
    )
    db.save_scan_run(run)
    return run


def prepare_analysis(db: Database, config: AppConfig, now: datetime) -> tuple[AnalysisInput, PreparedState]:
    analysis_input = build_analysis_input(db, config, now)
    state = save_prepared_state(db, analysis_input)
    return analysis_input, state


def write_prepared_input(analysis_input: AnalysisInput, out: Path) -> None:
    path = out.expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(analysis_input.model_dump_json(indent=2), encoding="utf-8")


def apply_analysis_data(
    db: Database,
    config: AppConfig,
    state: PreparedState,
    data: dict[str, Any],
    now: datetime,
) -> ApplyStats:
    validated: list[ValidatedProposal] = validate_result_data(data, state, db, config.privacy)
    apply_time_transitions(db, now)
    revalidate_opportunities(db, now)
    stats = apply_proposals(db, config, validated, now)
    advance_watermark(db, state.prepared_at)
    return stats


def run_mock_analysis(db: Database, config: AppConfig, now: datetime) -> tuple[AnalysisInput, ApplyStats]:
    analysis_input, state = prepare_analysis(db, config, now)
    result = mock_analyze(analysis_input)
    stats = apply_analysis_data(db, config, state, result.model_dump(mode="json"), now)
    return analysis_input, stats


def analyze_prepare(db: Database, config: AppConfig, out: Path, now: datetime) -> AnalysisInput:
    analysis_input, _state = prepare_analysis(db, config, now)
    write_prepared_input(analysis_input, out)
    record_run(
        db,
        config,
        started_at=now,
        ended_at=now,
        analyzer_status="prepared",
        source_status={},
    )
    return analysis_input


def analyze_import(db: Database, config: AppConfig, path: Path, now: datetime) -> ApplyStats:
    try:
        state = load_prepared_state(db)
        if state is None:
            raise AnalysisValidationError(
                "no prepared analysis input exists; run `agent-radar analyze --prepare --out ...` first"
            )
        data = load_result_file(path)
        stats = apply_analysis_data(db, config, state, data, now)
    except Exception:
        record_run(
            db,
            config,
            started_at=now,
            ended_at=now,
            analyzer_status="failed",
            warning_count=1,
        )
        raise
    record_run(
        db,
        config,
        started_at=now,
        ended_at=now,
        analyzer_status="success",
    )
    return stats


def scan_mock(
    db: Database,
    config: AppConfig,
    now: datetime,
    collectors: list[Collector] | None = None,
) -> ScanOutcome:
    started = now
    collection = collect_sources(db, config, now, collectors)
    try:
        analysis_input, state = prepare_analysis(db, config, now)
        result = mock_analyze(analysis_input)
        stats = apply_analysis_data(db, config, state, result.model_dump(mode="json"), now)
    except Exception as exc:
        run = record_run(
            db,
            config,
            started_at=started,
            ended_at=now,
            source_status=collection.source_status,
            observation_count=collection.observation_count,
            analyzer_status="failed",
            warning_count=collection.warning_count + 1,
        )
        return ScanOutcome(
            run=run,
            source_status=collection.source_status,
            observation_count=collection.observation_count,
            analyzer_status="failed",
            error=str(exc),
        )
    warning_count = _attach_auto_research(db, config, now, collection.source_status, collection.warning_count)
    run = record_run(
        db,
        config,
        started_at=started,
        ended_at=now,
        source_status=collection.source_status,
        observation_count=collection.observation_count,
        analyzer_status="success",
        warning_count=warning_count,
    )
    return ScanOutcome(
        run=run,
        source_status=collection.source_status,
        observation_count=collection.observation_count,
        analyzer_status="success",
        stats=stats,
    )


def scan_external(
    db: Database,
    config: AppConfig,
    now: datetime,
    *,
    confirmed: bool,
    collectors: list[Collector] | None = None,
    analysis_input: AnalysisInput | None = None,
    state: PreparedState | None = None,
    collection: CollectionOutcome | None = None,
) -> ScanOutcome:
    started = now
    if collection is None:
        collection = collect_sources(db, config, now, collectors)
    if not confirmed:
        run = record_run(
            db,
            config,
            started_at=started,
            ended_at=now,
            source_status=collection.source_status,
            observation_count=collection.observation_count,
            analyzer_status="failed",
            warning_count=collection.warning_count + 1,
        )
        return ScanOutcome(
            run=run,
            source_status=collection.source_status,
            observation_count=collection.observation_count,
            analyzer_status="failed",
            error="external send was not confirmed",
        )
    if analysis_input is None or state is None:
        analysis_input, state = prepare_analysis(db, config, now)
    try:
        data = run_external_analyzer(config, analysis_input)
        stats = apply_analysis_data(db, config, state, data, now)
    except Exception as exc:
        run = record_run(
            db,
            config,
            started_at=started,
            ended_at=now,
            source_status=collection.source_status,
            observation_count=collection.observation_count,
            analyzer_status="failed",
            warning_count=collection.warning_count + 1,
        )
        return ScanOutcome(
            run=run,
            source_status=collection.source_status,
            observation_count=collection.observation_count,
            analyzer_status="failed",
            error=str(exc),
        )
    warning_count = _attach_auto_research(db, config, now, collection.source_status, collection.warning_count)
    run = record_run(
        db,
        config,
        started_at=started,
        ended_at=now,
        source_status=collection.source_status,
        observation_count=collection.observation_count,
        analyzer_status="success",
        warning_count=warning_count,
    )
    return ScanOutcome(
        run=run,
        source_status=collection.source_status,
        observation_count=collection.observation_count,
        analyzer_status="success",
        stats=stats,
    )


def run_digest(
    db: Database, config: AppConfig, now: datetime, output_format: str = "markdown"
) -> DigestResult:
    apply_time_transitions(db, now)
    revalidate_opportunities(db, now)
    result = build_digest(db, config, now, output_format)
    if not result.empty:
        record_digest_delivery(db, result, now, output_format)
    return result


def run_handoff(db: Database, opportunity_id: str, now: datetime) -> tuple[str, int]:
    apply_time_transitions(db, now)
    revalidate_opportunities(db, now)
    return build_handoff(db, opportunity_id, now)


def purge_data(
    db: Database,
    config: AppConfig,
    now: datetime,
    *,
    older_than_days: int | None = None,
    all_data: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    if all_data:
        tables = [
            "observations",
            "opportunities",
            "opportunity_evidence",
            "feedback",
            "scan_runs",
            "exports",
            "checkpoints",
            "hub_outbox",
        ]
        counts = {table: db.count(table) for table in tables}
        if not dry_run:
            db.clear_all_data()
        return {"mode": "all", "dry_run": dry_run, "counts": counts}
    days = older_than_days if older_than_days is not None else config.privacy.retention_days
    cutoff = now - timedelta(days=days)
    cutoff_iso = to_iso(cutoff) or ""
    ids = db.list_observation_ids_before(cutoff_iso)
    if dry_run:
        return {
            "mode": "retention",
            "dry_run": True,
            "cutoff": cutoff_iso,
            "observations": len(ids),
        }
    deleted = db.delete_observations_before(cutoff_iso)
    invalidated = revalidate_opportunities(db, now)
    return {
        "mode": "retention",
        "dry_run": False,
        "cutoff": cutoff_iso,
        "observations_deleted": len(deleted),
        "opportunities_invalidated": invalidated,
    }


def doctor_info(config: AppConfig, config_path: Path, db: Database) -> dict[str, Any]:
    data_dir = resolve_data_dir(config)
    writable = False
    try:
        probe = data_dir / f".agent-radar-write-test-{uuid.uuid4().hex}"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        writable = True
    except OSError:
        writable = False
    token_env = config.collectors.github.token_env
    parsed = urlsplit(config.collectors.github.api_base_url)
    base_host = parsed.hostname or ""
    if parsed.port:
        base_host = f"{base_host}:{parsed.port}"
    latest = db.latest_scan_run()
    latest_success = db.latest_successful_scan_run()
    latest_partial = bool(
        latest is not None
        and (
            latest.analyzer_status != "success"
            or any(not status.get("ok", False) for status in latest.source_status.values())
        )
    )
    auto = config.analysis.auto_research
    hub = config.integrations.agent_hub
    duplicate_groups = db.duplicate_observation_groups()
    return {
        "config_path": str(config_path),
        "config_exists": config_path.exists(),
        "config_version": config_version(config),
        "data_dir": str(data_dir),
        "database": str(db.path),
        "data_dir_writable": writable,
        "schema_version": db.schema_version(),
        "timezone": config.general.timezone,
        "observations": db.count("observations"),
        "opportunities": db.count("opportunities"),
        "scan_runs": db.count("scan_runs"),
        "exports": db.count("exports"),
        "hub_outbox": db.count("hub_outbox"),
        "latest_scan_status": latest.analyzer_status if latest else None,
        "latest_scan_partial": latest_partial,
        "latest_scan": (
            {
                "id": latest.id,
                "ended_at": to_iso(latest.ended_at),
                "warning_count": latest.warning_count,
            }
            if latest
            else None
        ),
        "latest_successful_scan": (
            {
                "id": latest_success.id,
                "ended_at": to_iso(latest_success.ended_at),
                "warning_count": latest_success.warning_count,
            }
            if latest_success
            else None
        ),
        "unreviewed_opportunities": len(db.list_opportunities(status=Status.new.value)),
        "schedule": {
            "daily_at": config.general.schedule_daily_at,
            "timezone": config.general.timezone,
            "next_run": to_iso(
                next_daily_run(
                    config.general.schedule_daily_at,
                    config.general.timezone,
                    latest.ended_at if latest else datetime.now().astimezone(),
                )
            )
            if config.general.schedule_daily_at
            else None,
            "lock": lock_status(data_dir / "agent-radar.lock"),
        },
        "auto_research": {
            "enabled": auto.enabled,
            "categories": auto.categories,
            "per_scan_limit": auto.per_scan_limit,
            "daily_limit": auto.daily_limit,
            "cache_days": auto.cache_days,
            "today_count": research_today_count(db, config, datetime.now().astimezone()),
        },
        "agent_hub": {
            "enabled": hub.enabled,
            "outbox_dir": str(resolve_outbox_dir(config)),
            "contract_version": hub.contract_version,
            "max_items": hub.max_items,
            "include_review_candidates": hub.include_review_candidates,
            "include_execution_requests": hub.include_execution_requests,
            "pending_count": len(db.list_hub_outbox()),
        },
        "duplicate_observation_groups": len(duplicate_groups),
        "local_collector": {
            "enabled": config.collectors.local.enabled,
            "roots": len(config.collectors.local.roots),
            "existing_roots": sum(1 for root in config.collectors.local.roots if Path(root.path).is_dir()),
            "sensitive_roots_allowed": config.privacy.allow_sensitive_sources,
        },
        "github_collector": {
            "enabled": config.collectors.github.enabled,
            "repos": len(config.collectors.github.repos),
            "token_env": token_env,
            "token_set": bool(os.environ.get(token_env)),
            "api_host": base_host,
        },
        "external_analyzer": {
            "enabled": config.analysis.external.enabled,
            "adapter": config.analysis.external.adapter,
            "command_configured": bool(config.analysis.external.command),
            "timeout_seconds": config.analysis.external.timeout_seconds,
            "max_output_bytes": config.analysis.external.max_output_bytes,
        },
        "oss": {
            "api_host": urlsplit(config.collectors.oss.api_base_url).hostname or "",
            "token_env": config.collectors.oss.token_env,
            "token_set": bool(os.environ.get(config.collectors.oss.token_env)),
            "limit": config.collectors.oss.limit,
            "verify_readme": config.collectors.oss.verify_readme,
            "verify_open_issues": config.collectors.oss.verify_open_issues,
        },
        "privacy": {
            "allow_sensitive_sources": config.privacy.allow_sensitive_sources,
            "retention_days": config.privacy.retention_days,
            "max_external_chars": config.privacy.max_external_chars,
        },
    }


def dump_json(value: Any) -> str:
    # Keep machine-readable output valid on narrow Windows console code pages.
    return json.dumps(value, ensure_ascii=True, indent=2, sort_keys=True)


__all__ = [
    "AnalysisValidationError",
    "CollectionOutcome",
    "HandoffError",
    "ScanOutcome",
    "analyze_import",
    "analyze_prepare",
    "apply_analysis_data",
    "collect_sources",
    "database_path",
    "doctor_info",
    "dump_json",
    "open_database",
    "prepare_analysis",
    "purge_data",
    "record_run",
    "run_digest",
    "run_handoff",
    "run_mock_analysis",
    "scan_external",
    "scan_mock",
    "write_prepared_input",
]
