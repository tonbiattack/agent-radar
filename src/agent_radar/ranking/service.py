"""Ranking, deduplication, feedback and evidence lifecycle."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from ..config import AppConfig
from ..models import Decision, Evidence, Feedback, Opportunity, ProposedOpportunity, Status
from ..privacy import redact_text
from ..storage import Database
from ..util import stable_id
from .dedupe import (
    find_similar,
    make_fingerprint,
    merge_evidence,
    opportunity_content_hash,
)
from .scoring import compute_score


@dataclass
class ApplyStats:
    created: int = 0
    updated: int = 0
    suppressed: int = 0
    unchanged: int = 0
    below_threshold: int = 0
    reopened: int = 0


def _build_updated(
    existing: Opportunity,
    proposal: ProposedOpportunity,
    *,
    score: float,
    evidence: list[Evidence],
    content_hash: str,
    now: datetime,
    status: Status,
    notified_hash: str | None,
    snoozed_until: datetime | None,
    resolved_at: datetime | None,
    evidence_valid: bool,
) -> Opportunity:
    return existing.model_copy(
        update={
            "category": proposal.category,
            "title": proposal.title,
            "problem": proposal.problem,
            "proposal": proposal.proposal,
            "rationale": proposal.rationale,
            "next_action": proposal.next_action,
            "confidence": proposal.confidence,
            "impact": proposal.impact,
            "relevance": proposal.relevance,
            "effort": proposal.effort,
            "novelty": proposal.novelty,
            "score": score,
            "status": status,
            "updated_at": now,
            "content_hash": content_hash,
            "notified_hash": notified_hash,
            "snoozed_until": snoozed_until,
            "resolved_at": resolved_at,
            "evidence": evidence,
            "evidence_valid": evidence_valid,
        }
    )


def apply_proposals(
    db: Database,
    config: AppConfig,
    proposals: list,
    now: datetime,
) -> ApplyStats:
    stats = ApplyStats()
    weights = config.analysis.weights
    min_score = config.analysis.min_score
    threshold = config.analysis.similarity_threshold
    for item in proposals:
        proposal = item.proposal
        score = compute_score(proposal, weights)
        if score < min_score:
            stats.below_threshold += 1
            continue
        source_ids: list[str] = []
        for evidence_item in item.evidence:
            observation = db.get_observation(evidence_item.observation_id)
            if observation is not None:
                source_ids.append(observation.source_id)
        fingerprint = make_fingerprint(proposal.category, proposal.problem, source_ids)
        existing = db.find_by_fingerprint(fingerprint)
        if existing is None:
            existing = find_similar(
                db.list_opportunities(include_invalid=True),
                category=proposal.category,
                title=proposal.title,
                problem=proposal.problem,
                threshold=threshold,
                evidence_observation_ids={ev.observation_id for ev in item.evidence},
            )
        evidence = item.evidence
        content_hash = opportunity_content_hash(
            category=proposal.category,
            title=proposal.title,
            problem=proposal.problem,
            proposal=proposal.proposal,
            rationale=proposal.rationale,
            next_action=proposal.next_action,
            confidence=proposal.confidence,
            impact=proposal.impact,
            relevance=proposal.relevance,
            effort=proposal.effort,
            novelty=proposal.novelty,
            score=score,
            evidence=evidence,
        )
        if existing is None:
            opportunity = Opportunity(
                id=stable_id("opp", fingerprint),
                category=proposal.category,
                title=proposal.title,
                problem=proposal.problem,
                proposal=proposal.proposal,
                rationale=proposal.rationale,
                next_action=proposal.next_action,
                evidence=evidence,
                confidence=proposal.confidence,
                impact=proposal.impact,
                relevance=proposal.relevance,
                effort=proposal.effort,
                novelty=proposal.novelty,
                score=score,
                fingerprint=fingerprint,
                status=Status.new,
                created_at=now,
                updated_at=now,
                content_hash=content_hash,
                notified_hash=None,
                evidence_valid=True,
            )
            db.insert_opportunity(opportunity)
            stats.created += 1
            continue

        merged = merge_evidence(existing.evidence, evidence)
        merged_hash = opportunity_content_hash(
            category=proposal.category,
            title=proposal.title,
            problem=proposal.problem,
            proposal=proposal.proposal,
            rationale=proposal.rationale,
            next_action=proposal.next_action,
            confidence=proposal.confidence,
            impact=proposal.impact,
            relevance=proposal.relevance,
            effort=proposal.effort,
            novelty=proposal.novelty,
            score=score,
            evidence=merged,
        )

        if existing.status == Status.new:
            if merged_hash == existing.content_hash:
                stats.unchanged += 1
                continue
            db.update_opportunity(
                _build_updated(
                    existing,
                    proposal,
                    score=score,
                    evidence=merged,
                    content_hash=merged_hash,
                    now=now,
                    status=Status.new,
                    notified_hash=existing.notified_hash,
                    snoozed_until=existing.snoozed_until,
                    resolved_at=existing.resolved_at,
                    evidence_valid=True,
                )
            )
            stats.updated += 1
        elif existing.status == Status.accepted:
            if merged_hash == existing.content_hash:
                stats.unchanged += 1
                continue
            db.update_opportunity(
                _build_updated(
                    existing,
                    proposal,
                    score=score,
                    evidence=merged,
                    content_hash=merged_hash,
                    now=now,
                    status=Status.accepted,
                    notified_hash=existing.notified_hash,
                    snoozed_until=existing.snoozed_until,
                    resolved_at=existing.resolved_at,
                    evidence_valid=True,
                )
            )
            stats.updated += 1
        elif existing.status == Status.rejected:
            if merged_hash != existing.content_hash:
                db.update_opportunity(
                    _build_updated(
                        existing,
                        proposal,
                        score=score,
                        evidence=merged,
                        content_hash=merged_hash,
                        now=now,
                        status=Status.rejected,
                        notified_hash=existing.notified_hash,
                        snoozed_until=existing.snoozed_until,
                        resolved_at=existing.resolved_at,
                        evidence_valid=True,
                    )
                )
            stats.suppressed += 1
        elif existing.status == Status.snoozed:
            expired = existing.snoozed_until is not None and existing.snoozed_until <= now
            if expired:
                db.update_opportunity(
                    _build_updated(
                        existing,
                        proposal,
                        score=score,
                        evidence=merged,
                        content_hash=merged_hash,
                        now=now,
                        status=Status.new,
                        notified_hash=None,
                        snoozed_until=None,
                        resolved_at=existing.resolved_at,
                        evidence_valid=True,
                    )
                )
                stats.updated += 1
            else:
                if merged_hash != existing.content_hash:
                    db.update_opportunity(
                        _build_updated(
                            existing,
                            proposal,
                            score=score,
                            evidence=merged,
                            content_hash=merged_hash,
                            now=now,
                            status=Status.snoozed,
                            notified_hash=existing.notified_hash,
                            snoozed_until=existing.snoozed_until,
                            resolved_at=existing.resolved_at,
                            evidence_valid=True,
                        )
                    )
                stats.suppressed += 1
        elif existing.status == Status.resolved:
            existing_ids = {ev.observation_id for ev in existing.evidence}
            new_ids = {ev.observation_id for ev in evidence} - existing_ids
            major_change = False
            for observation_id in new_ids:
                observation = db.get_observation(observation_id)
                if observation is not None and (
                    existing.resolved_at is None or observation.collected_at > existing.resolved_at
                ):
                    major_change = True
                    break
            if major_change:
                db.update_opportunity(
                    _build_updated(
                        existing,
                        proposal,
                        score=score,
                        evidence=merged,
                        content_hash=merged_hash,
                        now=now,
                        status=Status.new,
                        notified_hash=None,
                        snoozed_until=existing.snoozed_until,
                        resolved_at=None,
                        evidence_valid=True,
                    )
                )
                stats.reopened += 1
            else:
                stats.suppressed += 1
        elif existing.status == Status.invalidated:
            new_evidence = list(evidence)
            db.update_opportunity(
                _build_updated(
                    existing,
                    proposal,
                    score=score,
                    evidence=new_evidence,
                    content_hash=opportunity_content_hash(
                        category=proposal.category,
                        title=proposal.title,
                        problem=proposal.problem,
                        proposal=proposal.proposal,
                        rationale=proposal.rationale,
                        next_action=proposal.next_action,
                        confidence=proposal.confidence,
                        impact=proposal.impact,
                        relevance=proposal.relevance,
                        effort=proposal.effort,
                        novelty=proposal.novelty,
                        score=score,
                        evidence=new_evidence,
                    ),
                    now=now,
                    status=Status.new,
                    notified_hash=None,
                    snoozed_until=existing.snoozed_until,
                    resolved_at=None,
                    evidence_valid=True,
                )
            )
            stats.reopened += 1
    return stats


def apply_time_transitions(db: Database, now: datetime) -> int:
    changed = 0
    for opportunity in db.list_opportunities(status=Status.snoozed):
        if opportunity.snoozed_until is not None and opportunity.snoozed_until <= now:
            updated = opportunity.model_copy(
                update={
                    "status": Status.new,
                    "snoozed_until": None,
                    "notified_hash": None,
                    "updated_at": now,
                }
            )
            db.update_opportunity(updated)
            changed += 1
    return changed


def revalidate_opportunities(db: Database, now: datetime) -> int:
    invalidated = 0
    for opportunity in db.list_opportunities(include_invalid=True):
        if opportunity.status == Status.invalidated:
            continue
        valid = True
        for evidence in opportunity.evidence:
            observation = db.get_observation(evidence.observation_id)
            if (
                observation is None
                or not observation.active
                or observation.content_hash != evidence.content_hash
            ):
                valid = False
                break
        if not valid:
            updated = opportunity.model_copy(
                update={
                    "status": Status.invalidated,
                    "evidence_valid": False,
                    "updated_at": now,
                }
            )
            db.update_opportunity(updated)
            invalidated += 1
        elif not opportunity.evidence_valid:
            db.update_opportunity(opportunity.model_copy(update={"evidence_valid": True}))
    return invalidated


def evidence_is_valid(db: Database, opportunity: Opportunity) -> bool:
    if not opportunity.evidence:
        return False
    for evidence in opportunity.evidence:
        observation = db.get_observation(evidence.observation_id)
        if observation is None or not observation.active or observation.content_hash != evidence.content_hash:
            return False
    return True


def apply_feedback(
    db: Database,
    config: AppConfig,
    opportunity_id: str,
    decision: Decision | str,
    reason: str | None,
    snoozed_until: datetime | None,
    now: datetime,
) -> Opportunity:
    opportunity = db.get_opportunity(opportunity_id)
    if opportunity is None:
        raise ValueError(f"unknown opportunity: {opportunity_id}")
    decision_value = decision if isinstance(decision, Decision) else Decision(decision)
    if decision_value == Decision.snoozed and snoozed_until is None:
        raise ValueError("snoozed requires --until")
    if decision_value == Decision.snoozed and snoozed_until is not None and snoozed_until <= now:
        raise ValueError("snooze until must be in the future")
    redacted_reason = None
    if reason:
        redacted_reason, _ = redact_text(reason, config.privacy)
    new_status = Status(decision_value.value)
    updated = opportunity.model_copy(
        update={
            "status": new_status,
            "snoozed_until": snoozed_until if decision_value == Decision.snoozed else None,
            "resolved_at": now if decision_value == Decision.resolved else None,
            "notified_hash": None if decision_value == Decision.snoozed else opportunity.notified_hash,
            "updated_at": now,
        }
    )
    db.update_opportunity(updated)
    db.add_feedback(
        Feedback(
            opportunity_id=opportunity_id,
            decision=decision_value,
            reason=redacted_reason,
            snoozed_until=snoozed_until if decision_value == Decision.snoozed else None,
            created_at=now,
        )
    )
    return updated
