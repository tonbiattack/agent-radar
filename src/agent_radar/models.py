"""Shared data models."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class Category(StrEnum):
    repeated_friction = "repeated_friction"
    automation = "automation"
    oss_discovery = "oss_discovery"
    unresolved_task = "unresolved_task"
    repo_improvement = "repo_improvement"
    knowledge_connection = "knowledge_connection"


class Status(StrEnum):
    new = "new"
    accepted = "accepted"
    rejected = "rejected"
    snoozed = "snoozed"
    resolved = "resolved"
    invalidated = "invalidated"


class Decision(StrEnum):
    accepted = "accepted"
    rejected = "rejected"
    snoozed = "snoozed"
    resolved = "resolved"


class Observation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    source_type: str
    source_id: str
    source_uri: str | None = None
    occurred_at: datetime | None = None
    collected_at: datetime
    content_hash: str
    text_redacted: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    sensitivity: Literal["normal", "sensitive"] = "normal"
    active: bool = True


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    observation_id: str
    locator: str
    quote: str | None = None
    content_hash: str


class Opportunity(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    category: Category
    title: str
    problem: str
    proposal: str
    rationale: str
    next_action: str
    evidence: list[Evidence] = Field(default_factory=list)
    confidence: float
    impact: float
    relevance: float
    effort: float
    novelty: float
    score: float
    fingerprint: str
    status: Status
    created_at: datetime
    updated_at: datetime
    content_hash: str = ""
    notified_hash: str | None = None
    snoozed_until: datetime | None = None
    resolved_at: datetime | None = None
    evidence_valid: bool = True


class Feedback(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int | None = None
    opportunity_id: str
    decision: Decision
    reason: str | None = None
    snoozed_until: datetime | None = None
    created_at: datetime


class ScanRun(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    started_at: datetime
    ended_at: datetime
    source_status: dict[str, Any] = Field(default_factory=dict)
    observation_count: int = 0
    analyzer_status: str = "skipped"
    warning_count: int = 0
    config_version: str = ""
    prompt_version: str = ""


class Export(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int | None = None
    run_id: str | None = None
    created_at: datetime
    opportunity_ids: list[str] = Field(default_factory=list)
    delivery_channel: str
    content_hash: str


class ProposedOpportunity(BaseModel):
    """Strict schema for a proposal returned by any analyzer or manual exchange."""

    model_config = ConfigDict(extra="forbid")

    category: Category
    title: str = Field(min_length=1, max_length=300)
    problem: str = Field(min_length=1, max_length=4000)
    proposal: str = Field(min_length=1, max_length=4000)
    rationale: str = Field(min_length=1, max_length=4000)
    next_action: str = Field(min_length=1, max_length=4000)
    evidence_ids: list[str] = Field(min_length=1)
    confidence: float = Field(ge=0, le=1)
    impact: float = Field(ge=0, le=1)
    relevance: float = Field(ge=0, le=1)
    effort: float = Field(ge=0, le=1)
    novelty: float = Field(ge=0, le=1)


class AnalysisResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1"] = "1"
    input_id: str = Field(min_length=1)
    prepared_at: str | None = None
    analyzer: str = "manual"
    opportunities: list[ProposedOpportunity] = Field(default_factory=list)
