"""Strict validation of analyzer results before they can touch stored proposals."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from ..config import PrivacyConfig
from ..models import AnalysisResult, Category, Evidence, ProposedOpportunity
from ..privacy import redact_text
from ..storage import Database
from ..util import truncate_text
from .exchange import PreparedState, observation_locator


class AnalysisValidationError(Exception):
    """Raised when an analyzer result is malformed or references stale/unknown evidence."""


@dataclass
class ValidatedProposal:
    proposal: ProposedOpportunity
    evidence: list[Evidence]


def load_result_file(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise AnalysisValidationError(f"cannot read analysis result: {path}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise AnalysisValidationError(f"analysis result is not valid JSON: {exc.msg}") from exc
    if not isinstance(data, dict):
        raise AnalysisValidationError("analysis result must be a JSON object")
    return data


def _pydantic_error(exc: ValidationError) -> str:
    parts = []
    for error in exc.errors(include_url=False):
        location = ".".join(str(item) for item in error.get("loc", ())) or "<root>"
        parts.append(f"{location}: {error.get('msg', 'invalid value')}")
    return "; ".join(parts[:8])


def validate_result_data(
    data: dict[str, Any],
    prepared: PreparedState | None,
    db: Database,
    privacy: PrivacyConfig | None = None,
) -> list[ValidatedProposal]:
    if prepared is None:
        raise AnalysisValidationError(
            "no prepared analysis input exists; run `agent-radar analyze --prepare` first"
        )
    try:
        result = AnalysisResult.model_validate(data)
    except ValidationError as exc:
        raise AnalysisValidationError(f"invalid analysis result schema: {_pydantic_error(exc)}") from exc
    if result.input_id != prepared.input_id:
        raise AnalysisValidationError("analysis result input_id does not match the prepared input")
    if result.prepared_at and result.prepared_at != prepared.prepared_at:
        raise AnalysisValidationError("analysis result prepared_at does not match the prepared input")
    if len(result.opportunities) > 1000:
        raise AnalysisValidationError("analysis result contains too many opportunities")

    validated: list[ValidatedProposal] = []
    for index, proposal in enumerate(result.opportunities):
        label = f"opportunities[{index}]"
        fields = {
            "title": proposal.title,
            "problem": proposal.problem,
            "proposal": proposal.proposal,
            "rationale": proposal.rationale,
            "next_action": proposal.next_action,
        }
        if privacy is not None:
            fields = {key: redact_text(value, privacy)[0] for key, value in fields.items()}
        cleaned = proposal.model_copy(update={key: value.strip() for key, value in fields.items()})
        if not all(
            [cleaned.title, cleaned.problem, cleaned.proposal, cleaned.rationale, cleaned.next_action]
        ):
            raise AnalysisValidationError(f"{label}: required text fields must not be blank")
        evidence_ids = list(dict.fromkeys(cleaned.evidence_ids))
        if not evidence_ids:
            raise AnalysisValidationError(f"{label}: evidence_ids must not be empty")
        if cleaned.category in {Category.automation, Category.repeated_friction} and len(evidence_ids) < 2:
            raise AnalysisValidationError(
                f"{label}: category {cleaned.category.value} requires at least two distinct observations"
            )
        evidence: list[Evidence] = []
        for evidence_id in evidence_ids:
            prepared_item = prepared.evidence.get(evidence_id)
            if prepared_item is None:
                raise AnalysisValidationError(f"{label}: unknown evidence_id {evidence_id!r}")
            observation = db.get_observation(evidence_id)
            if observation is None or not observation.active:
                raise AnalysisValidationError(
                    f"{label}: evidence {evidence_id!r} is missing or no longer active"
                )
            if observation.content_hash != prepared_item.content_hash:
                raise AnalysisValidationError(
                    f"{label}: evidence {evidence_id!r} changed since prepare; prepare again"
                )
            evidence.append(
                Evidence(
                    observation_id=evidence_id,
                    locator=prepared_item.locator or observation_locator(observation),
                    quote=truncate_text(observation.text_redacted.strip(), 240),
                    content_hash=observation.content_hash,
                )
            )
        if (
            cleaned.category in {Category.automation, Category.repeated_friction}
            and len({item.content_hash for item in evidence}) < 2
        ):
            raise AnalysisValidationError(
                f"{label}: category {cleaned.category.value} requires at least two distinct evidence contents"
            )
        validated.append(ValidatedProposal(proposal=cleaned, evidence=evidence))
    return validated
