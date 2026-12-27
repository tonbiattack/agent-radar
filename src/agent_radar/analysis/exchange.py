"""Analyzer exchange schemas and prepared-input bookkeeping."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from ..models import Observation
from ..storage import Database
from ..util import canonical_json, parse_iso, to_iso


class InputObservation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    source_type: str
    source_id: str
    source_uri: str | None = None
    occurred_at: str | None = None
    collected_at: str
    content_hash: str
    text: str
    locator: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    sensitivity: str = "normal"


class Candidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    new_observation_ids: list[str]
    observation_ids: list[str]
    shared_terms: list[str] = Field(default_factory=list)
    reason: str


class AnalysisInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1"] = "1"
    input_id: str
    prepared_at: str
    prompt_version: str
    untrusted_data: bool = True
    instructions: str
    limits: dict[str, Any] = Field(default_factory=dict)
    observations: list[InputObservation] = Field(default_factory=list)
    candidates: list[Candidate] = Field(default_factory=list)
    known_issues: list[dict[str, Any]] = Field(default_factory=list)
    existing_opportunities: list[dict[str, Any]] = Field(default_factory=list)
    truncated: bool = False
    warnings: list[str] = Field(default_factory=list)


class PreparedEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content_hash: str
    locator: str


class PreparedState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    input_id: str
    prepared_at: str
    evidence: dict[str, PreparedEvidence] = Field(default_factory=dict)


def observation_locator(observation: Observation) -> str:
    metadata = observation.metadata or {}
    locator = metadata.get("locator")
    if isinstance(locator, str) and locator:
        return locator
    if observation.source_uri:
        return observation.source_uri
    return f"{observation.source_type}:{observation.source_id}"


def to_input_observation(observation: Observation) -> InputObservation:
    return InputObservation(
        id=observation.id,
        source_type=observation.source_type,
        source_id=observation.source_id,
        source_uri=observation.source_uri,
        occurred_at=to_iso(observation.occurred_at),
        collected_at=to_iso(observation.collected_at) or "",
        content_hash=observation.content_hash,
        text=observation.text_redacted,
        locator=observation_locator(observation),
        metadata=observation.metadata,
        sensitivity=observation.sensitivity,
    )


def save_prepared_state(db: Database, analysis_input: AnalysisInput) -> PreparedState:
    evidence = {
        item.id: PreparedEvidence(content_hash=item.content_hash, locator=item.locator)
        for item in analysis_input.observations
    }
    state = PreparedState(
        input_id=analysis_input.input_id,
        prepared_at=analysis_input.prepared_at,
        evidence=evidence,
    )
    db.set_meta("prepared_input_id", state.input_id)
    db.set_meta("prepared_at", state.prepared_at)
    db.set_meta("prepared_evidence", canonical_json(state.model_dump(mode="json")))
    return state


def load_prepared_state(db: Database) -> PreparedState | None:
    input_id = db.get_meta("prepared_input_id")
    prepared_at = db.get_meta("prepared_at")
    raw_evidence = db.get_meta("prepared_evidence")
    if not input_id or not prepared_at or not raw_evidence:
        return None
    try:
        state = PreparedState.model_validate_json(raw_evidence)
    except ValueError:
        return None
    if state.input_id != input_id or state.prepared_at != prepared_at:
        return None
    return state


def advance_watermark(db: Database, prepared_at: str) -> None:
    current = db.get_meta("analysis_watermark")
    current_dt = parse_iso(current)
    prepared_dt = parse_iso(prepared_at)
    if prepared_dt is None:
        return
    if current_dt is None or prepared_dt > current_dt:
        db.set_meta("analysis_watermark", to_iso(prepared_dt) or prepared_at)
