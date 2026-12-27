"""Deterministic mock analyzer for local, network-free end-to-end runs."""

from __future__ import annotations

import re

from ..models import AnalysisResult, Category, ProposedOpportunity
from ..util import normalize_claim, stable_id
from .candidates import terms_from_parts
from .exchange import AnalysisInput, InputObservation

_AUTOMATION_WORDS = ("自動化", "手動", "毎回", "繰り返", "スクリプト", "automate", "manual", "repetitive")
_FRICTION_WORDS = ("不便", "困る", "面倒", "手間", "イライラ", "friction", "annoying", "手作業")
_UNRESOLVED_WORDS = ("未解決", "todo", "やること", "積み残し", "未対応", "pending", "unresolved")
_OSS_WORDS = ("oss", "代替", "ライブラリ", "既存ツール", "alternative", "open source")
_REPO_WORDS = ("改善", "リファクタ", "テスト", "ci", "readme", "バグ", "bug", "issue")


def mock_analyze(analysis_input: AnalysisInput) -> AnalysisResult:
    observations = {item.id: item for item in analysis_input.observations}
    proposals: list[ProposedOpportunity] = []
    seen: set[str] = set()
    for candidate in analysis_input.candidates:
        obs = [observations[obs_id] for obs_id in candidate.observation_ids if obs_id in observations]
        if not obs:
            continue
        evidence_obs = [item for item in obs if (item.metadata or {}).get("kind") != "repo"] or obs
        text = "\n".join(item.text for item in evidence_obs).lower()
        unique_ids = {item.id for item in evidence_obs}
        category = _choose_category(text, len(unique_ids), evidence_obs)
        if category is None:
            continue
        if category in {Category.automation, Category.repeated_friction} and len(unique_ids) < 2:
            continue
        term = _choose_term(candidate.shared_terms, evidence_obs)
        title = _title(category, term)
        problem = _problem(category, term, len(unique_ids), evidence_obs)
        key = stable_id("mockfp", category.value, normalize_claim(problem), *sorted(unique_ids))
        if key in seen:
            continue
        seen.add(key)
        evidence_ids = [item.id for item in evidence_obs[:8]]
        if len(evidence_ids) < 2 and category in {
            Category.automation,
            Category.repeated_friction,
        }:
            continue
        confidence = round(min(0.9, 0.55 + 0.1 * len(evidence_ids)), 2)
        effort = {
            Category.automation: 0.3,
            Category.unresolved_task: 0.25,
            Category.repeated_friction: 0.35,
            Category.oss_discovery: 0.5,
            Category.repo_improvement: 0.5,
            Category.knowledge_connection: 0.55,
        }[category]
        proposals.append(
            ProposedOpportunity(
                category=category,
                title=title,
                problem=problem,
                proposal=_proposal(category, term),
                rationale=_rationale(category, term, len(evidence_ids), evidence_obs),
                next_action=_next_action(category, term),
                evidence_ids=evidence_ids,
                confidence=confidence,
                impact=0.7,
                relevance=0.65,
                novelty=0.6,
                effort=effort,
            )
        )
    return AnalysisResult(
        input_id=analysis_input.input_id,
        prepared_at=analysis_input.prepared_at,
        analyzer="mock",
        opportunities=proposals,
    )


def _contains_any(text: str, words: tuple[str, ...]) -> bool:
    return any(word in text for word in words)


def _choose_category(text: str, count: int, observations: list[InputObservation]) -> Category | None:
    has_unresolved = _contains_any(text, _UNRESOLVED_WORDS)
    if count < 2:
        if has_unresolved:
            return Category.unresolved_task
        if _contains_any(text, _OSS_WORDS):
            return Category.oss_discovery
        if _contains_any(text, _REPO_WORDS) and any(
            (item.metadata or {}).get("kind") in {"issue", "pull_request", "repo"} for item in observations
        ):
            return Category.repo_improvement
        return None
    if _contains_any(text, _AUTOMATION_WORDS):
        return Category.automation
    if _contains_any(text, _FRICTION_WORDS):
        return Category.repeated_friction
    if has_unresolved:
        return Category.unresolved_task
    if _contains_any(text, _OSS_WORDS):
        return Category.oss_discovery
    if _contains_any(text, _REPO_WORDS):
        return Category.repo_improvement
    return Category.knowledge_connection


def _choose_term(shared_terms: list[str], observations: list[InputObservation]) -> str:
    if shared_terms:
        return shared_terms[0]
    terms: set[str] = set()
    for item in observations:
        terms.update(terms_from_parts(item.text, item.metadata or {}))
    filtered = sorted(
        (term for term in terms if 2 <= len(term) <= 16 and not re.fullmatch(r"\d+", term)),
        key=lambda term: (-len(term), term),
    )
    return filtered[0] if filtered else "関連する記録"


def _title(category: Category, term: str) -> str:
    templates = {
        Category.automation: f"{term} の繰り返し作業を自動化する",
        Category.repeated_friction: f"{term} の繰り返しの不便を減らす",
        Category.oss_discovery: f"{term} で使える既存 OSS を調査する",
        Category.unresolved_task: f"{term} の未完了事項を片付ける",
        Category.repo_improvement: f"{term} の改善機会を確認する",
        Category.knowledge_connection: f"{term} に関する記録を関連付ける",
    }
    return templates[category]


def _problem(category: Category, term: str, count: int, observations: list[InputObservation]) -> str:
    source_types = sorted({item.source_type for item in observations})
    sources = ", ".join(source_types) if source_types else "unknown"
    if category == Category.unresolved_task and count == 1:
        return f"「{term}」に関する未完了事項が 1 件の記録に残っている。"
    return f"{count} 件の記録（{sources}）で「{term}」に関する課題が確認された。"


def _proposal(category: Category, term: str) -> str:
    templates = {
        Category.automation: f"{term} の手順を小さな自動化に置き換え、再実行できる形にする。",
        Category.repeated_friction: (
            f"{term} で繰り返し発生している手間を特定し、テンプレートまたはツールで削減する。"
        ),
        Category.oss_discovery: (
            f"{term} を解決できる OSS を調査候補として挙げ、ライセンスと保守状況を確認する。"
        ),
        Category.unresolved_task: f"{term} の未完了事項を具体的な次の一手に分解して着手する。",
        Category.repo_improvement: (
            f"{term} に関連するリポジトリ改善を Issue または小さな PR として整理する。"
        ),
        Category.knowledge_connection: f"{term} に関する複数の記録を一つの知識メモに統合する。",
    }
    return templates[category]


def _rationale(category: Category, term: str, count: int, observations: list[InputObservation]) -> str:
    sources = sorted({item.source_type for item in observations})
    if category == Category.unresolved_task and count == 1:
        return "単発の未完了記録として検出した（mock analyzer）。繰り返しの主張はしていない。"
    return (
        f"{count} 件の観測が {len(sources)} 種類のソース（{', '.join(sources)}）に存在し、"
        "分析対象期間内の関連記録として検出した（mock analyzer）。"
    )


def _next_action(category: Category, term: str) -> str:
    templates = {
        Category.automation: f"「{term}」の手順を 1 つ選び、最小のスクリプトまたはテンプレートを試す。",
        Category.repeated_friction: f"「{term}」の発生箇所を確認し、削減案を 1 つ検証する。",
        Category.oss_discovery: f"「{term}」の候補を 1 つ選び、README とライセンス、最終更新日を確認する。",
        Category.unresolved_task: f"「{term}」の未完了事項を 1 つの具体的な作業に絞る。",
        Category.repo_improvement: f"「{term}」に関連する Issue を確認し、次の一手を決める。",
        Category.knowledge_connection: f"「{term}」の関連記録を 1 つのメモにまとめる。",
    }
    return templates[category]
