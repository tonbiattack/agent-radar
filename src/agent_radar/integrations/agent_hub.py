"""Local-only agent-hub contract export.

agent-hub is the execution/approval boundary. agent-radar never posts to Slack
or calls an agent API directly; it only writes reviewable JSON items to a
local outbox directory.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from ..config import AppConfig, resolve_data_dir
from ..models import Decision, Opportunity, Status
from ..privacy import redact_data
from ..ranking.service import evidence_is_valid
from ..storage import Database
from ..util import canonical_json, sha256_text, to_iso

CONTRACT = "agent_radar.agent_hub.v1"
SUPPORTED_CONTRACT_VERSION = "1"
REQUIRED_FIELDS = (
    "contract",
    "contract_version",
    "item_id",
    "created_at",
    "source",
    "opportunity_id",
    "kind",
    "owner_approved_in_radar",
    "requires_agent_hub_approval",
    "status",
    "category",
    "title",
    "problem",
    "proposal",
    "rationale",
    "next_action",
    "score",
    "confidence",
    "evidence",
    "execution_request",
    "idempotency_key",
    "content_hash",
)


class AgentHubContractError(ValueError):
    """Raised for an unsupported or unsafe agent-hub contract item."""


@dataclass
class AgentHubOutcome:
    outbox_dir: Path
    items_written: list[str] = field(default_factory=list)
    items_existing: list[str] = field(default_factory=list)
    items_skipped: int = 0
    items: list[dict[str, Any]] = field(default_factory=list)


def resolve_outbox_dir(config: AppConfig) -> Path:
    configured = config.integrations.agent_hub.outbox_dir
    if configured:
        return Path(configured).expanduser()
    return resolve_data_dir(config) / "agent-hub-outbox"


def _approved_feedback(db: Database, opportunity_id: str) -> dict[str, Any] | None:
    for feedback in reversed(db.list_feedback(opportunity_id)):
        if feedback.decision is Decision.accepted:
            return {
                "feedback_id": feedback.id,
                "decision": feedback.decision.value,
                "created_at": to_iso(feedback.created_at),
            }
    return None


def _evidence_payload(db: Database, opportunity: Opportunity) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for evidence in opportunity.evidence:
        observation = db.get_observation(evidence.observation_id)
        payload: dict[str, Any] = {
            "observation_id": evidence.observation_id,
            "locator": evidence.locator,
            "quote": evidence.quote,
            "content_hash": evidence.content_hash,
        }
        if observation is not None:
            payload.update(
                {
                    "source_type": observation.source_type,
                    "source_uri": observation.source_uri,
                    "occurred_at": to_iso(observation.occurred_at),
                }
            )
        result.append(payload)
    return result


def build_outbox_item(
    db: Database,
    config: AppConfig,
    opportunity: Opportunity,
    now: datetime,
) -> dict[str, Any]:
    settings = config.integrations.agent_hub
    if settings.contract_version != SUPPORTED_CONTRACT_VERSION:
        raise AgentHubContractError(
            f"unsupported agent-hub contract_version: {settings.contract_version!r} "
            f"(supported: {SUPPORTED_CONTRACT_VERSION!r})"
        )
    if not evidence_is_valid(db, opportunity):
        raise AgentHubContractError("opportunity evidence is not valid")
    if opportunity.status is Status.accepted:
        kind = "execution_request"
        approved = _approved_feedback(db, opportunity.id)
        if approved is None:
            raise AgentHubContractError("accepted opportunity has no owner approval record")
    else:
        kind = "review_candidate"
        approved = None

    payload: dict[str, Any] = {
        "contract": CONTRACT,
        "contract_version": settings.contract_version,
        "source": "agent-radar",
        "opportunity_id": opportunity.id,
        "kind": kind,
        "owner_approved_in_radar": kind == "execution_request",
        "requires_agent_hub_approval": True,
        "status": opportunity.status.value,
        "category": opportunity.category.value,
        "title": opportunity.title,
        "problem": opportunity.problem,
        "proposal": opportunity.proposal,
        "rationale": opportunity.rationale,
        "next_action": opportunity.next_action,
        "score": opportunity.score,
        "confidence": opportunity.confidence,
        "evidence": _evidence_payload(db, opportunity),
        "source_approval": approved,
        "execution_request": (
            {
                "requested": True,
                "approved_in_radar": True,
                "approved_at": approved["created_at"] if approved else None,
            }
            if kind == "execution_request"
            else None
        ),
    }
    redacted, _counts = redact_data(payload, config.privacy)
    if not isinstance(redacted, dict):
        raise AgentHubContractError("agent-hub item was not an object")
    content_hash = sha256_text(canonical_json(redacted))
    item_id = "ar-" + content_hash[:20]
    item = {
        **redacted,
        "item_id": item_id,
        "idempotency_key": item_id,
        "created_at": to_iso(now),
        "content_hash": content_hash,
    }
    validate_outbox_item(item)
    return item


def validate_outbox_item(item: dict[str, Any]) -> None:
    for field_name in REQUIRED_FIELDS:
        if field_name not in item:
            raise AgentHubContractError(f"agent-hub item is missing {field_name!r}")
    if item.get("contract") != CONTRACT:
        raise AgentHubContractError("agent-hub contract name is invalid")
    if not isinstance(item.get("item_id"), str) or not item["item_id"]:
        raise AgentHubContractError("agent-hub item_id is invalid")
    if item.get("idempotency_key") != item["item_id"]:
        raise AgentHubContractError("agent-hub idempotency_key must match item_id")
    if item.get("contract_version") != SUPPORTED_CONTRACT_VERSION:
        raise AgentHubContractError("agent-hub contract version is unsupported")
    kind = item.get("kind")
    if kind not in {"review_candidate", "execution_request"}:
        raise AgentHubContractError("agent-hub item kind is invalid")
    if item.get("requires_agent_hub_approval") is not True:
        raise AgentHubContractError("agent-hub approval must not be bypassed")
    if kind == "execution_request":
        if item.get("owner_approved_in_radar") is not True:
            raise AgentHubContractError("execution request lacks owner approval")
        request = item.get("execution_request")
        if not isinstance(request, dict) or request.get("requested") is not True:
            raise AgentHubContractError("execution request payload is invalid")
    else:
        if item.get("owner_approved_in_radar") is not False:
            raise AgentHubContractError("review candidate must not be marked approved")
        if item.get("execution_request") is not None:
            raise AgentHubContractError("review candidate must not contain an execution request")


def run_agent_hub_outbox(db: Database, config: AppConfig, now: datetime) -> AgentHubOutcome:
    settings = config.integrations.agent_hub
    if not settings.enabled:
        raise AgentHubContractError("agent-hub integration is disabled")
    if settings.contract_version != SUPPORTED_CONTRACT_VERSION:
        raise AgentHubContractError(f"unsupported agent-hub contract_version: {settings.contract_version!r}")
    outbox_dir = resolve_outbox_dir(config)
    outbox_dir.mkdir(parents=True, exist_ok=True)
    outcome = AgentHubOutcome(outbox_dir=outbox_dir)

    candidates = [item for item in db.list_opportunities() if evidence_is_valid(db, item)]
    if not settings.include_review_candidates:
        candidates = [item for item in candidates if item.status is not Status.new]
    if not settings.include_execution_requests:
        candidates = [item for item in candidates if item.status is not Status.accepted]
    candidates = [item for item in candidates if item.status in {Status.new, Status.accepted}]
    if len(candidates) > settings.max_items:
        outcome.items_skipped = len(candidates) - settings.max_items
        candidates = candidates[: settings.max_items]

    for opportunity in candidates:
        item = build_outbox_item(db, config, opportunity, now)
        item_id = str(item["item_id"])
        path = outbox_dir / f"{item_id}.json"
        existing = db.get_hub_outbox(item_id)
        if existing is not None and path.is_file():
            outcome.items_existing.append(item_id)
            continue
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(item, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        tmp.replace(path)
        db.add_hub_outbox(
            item_id=item_id,
            created_at=now,
            opportunity_id=opportunity.id,
            kind=str(item["kind"]),
            contract_version=str(item["contract_version"]),
            content_hash=str(item["content_hash"]),
            path=str(path),
        )
        outcome.items_written.append(item_id)
        outcome.items.append(item)
    return outcome
