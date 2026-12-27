"""Fingerprinting, similarity matching and notification content hashes."""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from ..models import Category, Evidence, Opportunity
from ..util import canonical_json, normalize_claim, sha256_text

_ASCII_RE = re.compile(r"[a-z0-9_]{2,}")
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]{2,}")


def make_fingerprint(category: Category | str, problem: str, evidence_source_ids: list[str]) -> str:
    category_value = category.value if isinstance(category, Category) else str(category)
    payload = [
        category_value,
        normalize_claim(problem),
        sorted(set(evidence_source_ids)),
    ]
    return "fp_" + sha256_text(canonical_json(payload))[:32]


def _tokens(value: str) -> set[str]:
    normalized = unicodedata.normalize("NFKC", value).lower()
    tokens = set(_ASCII_RE.findall(normalized))
    for run in _CJK_RE.findall(normalized):
        for index in range(0, len(run) - 1):
            tokens.add(run[index : index + 2])
    return tokens


def similarity(left: str, right: str) -> float:
    left_tokens = _tokens(left)
    right_tokens = _tokens(right)
    if not left_tokens or not right_tokens:
        return 0.0
    union = left_tokens | right_tokens
    if not union:
        return 0.0
    return len(left_tokens & right_tokens) / len(union)


def find_similar(
    existing: list[Opportunity],
    *,
    category: Category,
    title: str,
    problem: str,
    threshold: float,
    evidence_observation_ids: set[str],
) -> Opportunity | None:
    best: Opportunity | None = None
    best_score = 0.0
    for opportunity in existing:
        if opportunity.status.value == "invalidated" or opportunity.category != category:
            continue
        score = similarity(f"{opportunity.title} {opportunity.problem}", f"{title} {problem}")
        if score < threshold:
            continue
        shared_evidence = {item.observation_id for item in opportunity.evidence} & evidence_observation_ids
        if not shared_evidence and score < min(0.98, threshold + 0.15):
            continue
        if score > best_score:
            best = opportunity
            best_score = score
    return best


def merge_evidence(existing: list[Evidence], incoming: list[Evidence]) -> list[Evidence]:
    merged: dict[str, Evidence] = {item.observation_id: item for item in existing}
    for item in incoming:
        merged[item.observation_id] = item
    return sorted(merged.values(), key=lambda item: (item.locator, item.observation_id))


def opportunity_content_hash(
    *,
    category: Category,
    title: str,
    problem: str,
    proposal: str,
    rationale: str,
    next_action: str,
    confidence: float,
    impact: float,
    relevance: float,
    effort: float,
    novelty: float,
    score: float,
    evidence: list[Evidence],
) -> str:
    payload: dict[str, Any] = {
        "category": category.value,
        "title": title,
        "problem": problem,
        "proposal": proposal,
        "rationale": rationale,
        "next_action": next_action,
        "confidence": confidence,
        "impact": impact,
        "relevance": relevance,
        "effort": effort,
        "novelty": novelty,
        "score": score,
        "evidence": sorted(
            (
                {
                    "observation_id": item.observation_id,
                    "locator": item.locator,
                    "content_hash": item.content_hash,
                }
                for item in evidence
            ),
            key=lambda value: (value["locator"], value["observation_id"]),
        ),
    }
    return sha256_text(canonical_json(payload))
