"""Digest rendering and duplicate-delivery suppression."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from ..config import AppConfig
from ..models import Export, Opportunity
from ..ranking.scoring import confidence_label, effort_label
from ..ranking.service import evidence_is_valid
from ..storage import Database
from ..util import canonical_json, sha256_text, to_iso

EMPTY_MESSAGE = "新規の有益な提案なし"


@dataclass
class DigestResult:
    opportunities: list[Opportunity]
    text: str
    content_hash: str | None
    empty: bool


def _delivered_keys(db: Database, config: AppConfig, now: datetime) -> set[tuple[str, str]]:
    timezone = ZoneInfo(config.general.timezone)
    today = now.astimezone(timezone).date()
    keys: set[tuple[str, str]] = set()
    for export in db.list_exports(delivery_prefix="digest:"):
        if export.created_at.astimezone(timezone).date() != today:
            continue
        for opportunity_id in export.opportunity_ids:
            opportunity = db.get_opportunity(opportunity_id)
            content_hash = opportunity.content_hash if opportunity else ""
            keys.add((opportunity_id, content_hash))
    return keys


def select_deliverable(db: Database, config: AppConfig, now: datetime) -> list[Opportunity]:
    timezone = ZoneInfo(config.general.timezone)
    today = now.astimezone(timezone).date()
    delivered_ids: set[str] = set()
    for export in db.list_exports(delivery_prefix="digest:"):
        if export.created_at.astimezone(timezone).date() == today:
            delivered_ids.update(export.opportunity_ids)
    remaining = max(0, config.analysis.max_daily - len(delivered_ids))
    if remaining == 0:
        return []
    candidates = []
    for opportunity in db.list_opportunities(status="new"):
        if opportunity.score < config.analysis.min_score:
            continue
        if opportunity.notified_hash == opportunity.content_hash:
            continue
        if not evidence_is_valid(db, opportunity):
            continue
        candidates.append(opportunity)
    candidates.sort(key=lambda item: (-item.score, -item.confidence, item.id))
    return candidates[:remaining]


def render_markdown(opportunities: list[Opportunity], config: AppConfig, now: datetime) -> str:
    local_time = now.astimezone(ZoneInfo(config.general.timezone)).strftime("%Y-%m-%d %H:%M %Z")
    lines = [f"# agent-radar digest ({local_time})", ""]
    for opportunity in opportunities:
        locators = [evidence.locator for evidence in opportunity.evidence]
        shown = ", ".join(locators[:5])
        if len(locators) > 5:
            shown += f", ... (+{len(locators) - 5})"
        lines.append(f"[{opportunity.category.value}] {opportunity.title}")
        lines.append(f"問題: {opportunity.problem}")
        lines.append(f"根拠: {shown}")
        lines.append(f"なぜ今: {opportunity.rationale}")
        lines.append(f"提案: {opportunity.proposal}")
        lines.append(f"次の行動: {opportunity.next_action}")
        lines.append(
            f"推定工数: {effort_label(opportunity.effort)} / score: {opportunity.score:g} / "
            f"confidence: {confidence_label(opportunity.confidence)}"
        )
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def render_json(opportunities: list[Opportunity], config: AppConfig, now: datetime) -> str:
    payload = {
        "generated_at": to_iso(now),
        "timezone": config.general.timezone,
        "opportunities": [
            {
                "id": opportunity.id,
                "category": opportunity.category.value,
                "title": opportunity.title,
                "problem": opportunity.problem,
                "proposal": opportunity.proposal,
                "rationale": opportunity.rationale,
                "next_action": opportunity.next_action,
                "score": opportunity.score,
                "confidence": opportunity.confidence,
                "confidence_label": confidence_label(opportunity.confidence),
                "effort": opportunity.effort,
                "effort_label": effort_label(opportunity.effort),
                "status": opportunity.status.value,
                "evidence": [
                    {
                        "observation_id": evidence.observation_id,
                        "locator": evidence.locator,
                        "quote": evidence.quote,
                    }
                    for evidence in opportunity.evidence
                ],
            }
            for opportunity in opportunities
        ],
    }
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def build_digest(
    db: Database,
    config: AppConfig,
    now: datetime,
    output_format: str = "markdown",
) -> DigestResult:
    opportunities = select_deliverable(db, config, now)
    if not opportunities:
        if output_format == "json":
            text = (
                json.dumps(
                    {
                        "generated_at": to_iso(now),
                        "timezone": config.general.timezone,
                        "opportunities": [],
                        "message": EMPTY_MESSAGE,
                    },
                    ensure_ascii=False,
                    indent=2,
                    sort_keys=True,
                )
                + "\n"
            )
        else:
            text = EMPTY_MESSAGE + "\n"
        return DigestResult(opportunities=[], text=text, content_hash=None, empty=True)
    if output_format == "json":
        text = render_json(opportunities, config, now)
    else:
        text = render_markdown(opportunities, config, now)
    content_hash = sha256_text(canonical_json([[item.id, item.content_hash] for item in opportunities]))
    return DigestResult(
        opportunities=opportunities,
        text=text,
        content_hash=content_hash,
        empty=False,
    )


def record_digest_delivery(
    db: Database,
    result: DigestResult,
    now: datetime,
    output_format: str,
) -> None:
    if result.empty or result.content_hash is None:
        return
    latest = db.latest_scan_run()
    db.add_export(
        Export(
            run_id=latest.id if latest else None,
            created_at=now,
            opportunity_ids=[item.id for item in result.opportunities],
            delivery_channel=f"digest:{output_format}",
            content_hash=result.content_hash,
        )
    )
    for opportunity in result.opportunities:
        updated = opportunity.model_copy(
            update={"notified_hash": opportunity.content_hash, "updated_at": now}
        )
        db.update_opportunity(updated)
