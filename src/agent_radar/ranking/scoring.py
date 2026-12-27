"""Explainable, deterministic opportunity scoring."""

from __future__ import annotations

from ..config import ScoreWeights
from ..models import ProposedOpportunity


def compute_score(proposal: ProposedOpportunity, weights: ScoreWeights) -> float:
    raw = (
        weights.impact * proposal.impact
        + weights.relevance * proposal.relevance
        + weights.confidence * proposal.confidence
        + weights.novelty * proposal.novelty
        + weights.effort * (1.0 - proposal.effort)
    )
    return round(100.0 * raw, 2)


def confidence_label(value: float) -> str:
    if value >= 0.75:
        return "high"
    if value >= 0.5:
        return "medium"
    return "low"


def effort_label(value: float) -> str:
    if value <= 0.33:
        return "small"
    if value <= 0.66:
        return "medium"
    return "large"
