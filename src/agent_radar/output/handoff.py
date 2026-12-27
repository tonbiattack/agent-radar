"""Local-only handoff document for accepted opportunities."""

from __future__ import annotations

from datetime import UTC, datetime

from ..models import Export, Opportunity, Status
from ..ranking.scoring import confidence_label, effort_label
from ..ranking.service import evidence_is_valid
from ..storage import Database
from ..util import sha256_text, to_iso

_HASH_TIMESTAMP = datetime(1970, 1, 1, tzinfo=UTC)


class HandoffError(Exception):
    pass


def render_handoff(opportunity: Opportunity, now: datetime) -> str:
    lines = [
        f"# Handoff: {opportunity.title}",
        "",
        "## 依頼",
        "以下の提案について、実装または調査を検討してください。",
        "このファイルはローカルでの引き継ぎ用であり、コマンド実行・外部送信・自動投稿は行いません。",
        "",
        "## 提案",
        opportunity.proposal,
        "",
        "## 問題",
        opportunity.problem,
        "",
        "## なぜ今",
        opportunity.rationale,
        "",
        "## 次の行動",
        opportunity.next_action,
        "",
        f"- カテゴリ: {opportunity.category.value}",
        f"- 推定工数: {effort_label(opportunity.effort)}",
        f"- 確信度: {confidence_label(opportunity.confidence)}",
        f"- score: {opportunity.score:g}",
        f"- 作成日時: {to_iso(opportunity.created_at)}",
        "",
        "## 根拠",
    ]
    for evidence in opportunity.evidence:
        lines.append(f"- `{evidence.locator}`")
        if evidence.quote:
            quote = evidence.quote.replace("\n", " ").strip()
            lines.append(f"  > {quote}")
    lines.append("")
    lines.append(f"生成日時: {to_iso(now)}")
    lines.append("")
    return "\n".join(lines)


def build_handoff(db: Database, opportunity_id: str, now: datetime) -> tuple[str, int]:
    opportunity = db.get_opportunity(opportunity_id)
    if opportunity is None:
        raise HandoffError(f"unknown opportunity: {opportunity_id}")
    if opportunity.status != Status.accepted:
        raise HandoffError(f"handoff requires status accepted (current: {opportunity.status.value})")
    if not evidence_is_valid(db, opportunity):
        raise HandoffError("handoff refused: evidence is missing, inactive or changed")
    text = render_handoff(opportunity, now)
    # The generated timestamp changes on every call; hash the stable content so
    # unchanged handoffs remain idempotent in the delivery history.
    content_hash = sha256_text(render_handoff(opportunity, _HASH_TIMESTAMP))
    existing = any(
        export.delivery_channel == "handoff"
        and export.opportunity_ids == [opportunity_id]
        and export.content_hash == content_hash
        for export in db.list_exports("handoff")
    )
    if not existing:
        latest = db.latest_scan_run()
        db.add_export(
            Export(
                run_id=latest.id if latest else None,
                created_at=now,
                opportunity_ids=[opportunity_id],
                delivery_channel="handoff",
                content_hash=content_hash,
            )
        )
    return text, len(text)


def write_handoff(text: str, out: str | None) -> None:
    if out:
        from pathlib import Path

        path = Path(out).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
