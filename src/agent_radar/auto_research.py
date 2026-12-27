"""Automatic OSS research that is triggered by a successful scan."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .config import AppConfig
from .models import Category, Opportunity, Status
from .oss import OSSSearchOutcome, run_oss_search
from .privacy import redact_text
from .ranking.service import evidence_is_valid
from .storage import Database
from .util import parse_iso, sha256_text, to_iso

_SEARCH_BASE: dict[Category, str] = {
    Category.repeated_friction: "automation",
    Category.automation: "automation",
    Category.unresolved_task: "task management",
    Category.repo_improvement: "developer tools",
    Category.knowledge_connection: "knowledge management",
    Category.oss_discovery: "open source",
}

# Only these generic terms may be carried into a public search query. This keeps
# names, paths, URLs, and other identifying content out of the query.
_GENERIC_TERMS: tuple[str, ...] = (
    "python",
    "typescript",
    "javascript",
    "cli",
    "api",
    "github",
    "vscode",
    "notion",
    "slack",
    "discord",
    "obsidian",
    "markdown",
    "sqlite",
    "docker",
    "自動化",
    "手作業",
    "ワークフロー",
    "データ収集",
    "レポート",
    "メール",
    "カレンダー",
    "タスク",
    "ドキュメント",
    "ナレッジ",
    "検索",
    "通知",
    "同期",
    "バックアップ",
)
_SENSITIVE_FRAGMENT = re.compile(r"https?://|www\.|[A-Za-z]:\\|(?:^|\s)(?:\.{0,2}/)|\S+@\S+")


@dataclass
class AutoResearchOutcome:
    triggered: bool
    reason: str
    source_opportunity_id: str | None = None
    query: str | None = None
    opportunity_id: str | None = None
    search: OSSSearchOutcome | None = None
    error: str | None = None
    daily_count: int = 0


def _source_key(opportunity_id: str) -> str:
    return f"oss_research:source:{opportunity_id}"


def _query_key(query: str) -> str:
    return f"oss_research:query:{sha256_text(query)}"


def _date_key(day: str) -> str:
    return f"oss_research:date:{day}"


def _today(config: AppConfig, now: datetime) -> str:
    return now.astimezone(ZoneInfo(config.general.timezone)).date().isoformat()


def research_today_count(db: Database, config: AppConfig, now: datetime) -> int:
    raw = db.get_meta(_date_key(_today(config, now)))
    try:
        return max(0, int(raw or "0"))
    except ValueError:
        return 0


def _result_key(opportunity_id: str) -> str:
    return f"oss_research:result:{opportunity_id}"


def _cached(db: Database, key: str, now: datetime, cache_days: int) -> bool:
    if cache_days <= 0:
        return False
    raw = db.get_meta(key)
    if not raw:
        return False
    try:
        data = json.loads(raw)
        searched_at = parse_iso(data.get("searched_at"))
    except (json.JSONDecodeError, TypeError, ValueError, AttributeError):
        return False
    if searched_at is None:
        return False
    return now - searched_at < timedelta(days=cache_days)


def build_search_query(opportunity: Opportunity, config: AppConfig) -> str:
    """Generate a generalized public query without leaking private details."""
    settings = config.analysis.auto_research
    safe_title, _counts = redact_text(opportunity.title, config.privacy)
    if _SENSITIVE_FRAGMENT.search(safe_title):
        return ""
    lowered = safe_title.lower()
    terms = [term for term in _GENERIC_TERMS if term.lower() in lowered][:3]
    if not terms:
        return ""
    base = _SEARCH_BASE.get(opportunity.category, opportunity.category.value.replace("_", " "))
    query = " ".join([base, *terms]).strip()
    return query[: settings.max_query_chars]


def select_source_opportunity(db: Database, config: AppConfig, now: datetime) -> Opportunity | None:
    settings = config.analysis.auto_research
    allowed = set(settings.categories)
    candidates = [
        item
        for item in db.list_opportunities(status=Status.new.value)
        if item.category.value in allowed
        and evidence_is_valid(db, item)
        and db.get_meta(_result_key(item.id)) is None
    ]
    candidates.sort(key=lambda item: (-item.score, -item.confidence, item.id))
    for item in candidates:
        if _cached(db, _source_key(item.id), now, settings.cache_days):
            continue
        if build_search_query(item, config):
            return item
    return None


def run_auto_research(
    db: Database,
    config: AppConfig,
    now: datetime,
    *,
    search: Callable[..., OSSSearchOutcome] = run_oss_search,
    transport: Any = None,
    sleep: Callable[[float], None] | None = None,
    clock: Callable[[], float] | None = None,
) -> AutoResearchOutcome:
    """Run at most one opt-in OSS research after a successful analysis."""
    settings = config.analysis.auto_research
    if not settings.enabled:
        return AutoResearchOutcome(triggered=False, reason="disabled", daily_count=0)
    if settings.daily_limit == 0:
        return AutoResearchOutcome(triggered=False, reason="daily_limit", daily_count=0)

    count = research_today_count(db, config, now)
    if count >= settings.daily_limit:
        return AutoResearchOutcome(triggered=False, reason="daily_limit", daily_count=count)

    source = select_source_opportunity(db, config, now)
    if source is None:
        return AutoResearchOutcome(triggered=False, reason="no_source", daily_count=count)
    query = build_search_query(source, config)
    if not query:
        return AutoResearchOutcome(triggered=False, reason="no_query", daily_count=count)
    if _cached(db, _query_key(query), now, settings.cache_days):
        return AutoResearchOutcome(
            triggered=False,
            reason="cached",
            source_opportunity_id=source.id,
            query=query,
            daily_count=count,
        )

    count += 1
    db.set_meta(_date_key(_today(config, now)), str(count))
    kwargs: dict[str, Any] = {
        "source_opportunity_id": source.id,
        "limit": settings.per_scan_limit,
    }
    if transport is not None:
        kwargs["transport"] = transport
    if sleep is not None:
        kwargs["sleep"] = sleep
    if clock is not None:
        kwargs["clock"] = clock
    try:
        result = search(db, config, query, now, **kwargs)
    except Exception as exc:
        return AutoResearchOutcome(
            triggered=True,
            reason="search_failed",
            source_opportunity_id=source.id,
            query=query,
            error=f"{type(exc).__name__}: {exc}",
            daily_count=count,
        )

    searched = json.dumps(
        {
            "searched_at": to_iso(now),
            "source_opportunity_id": source.id,
            "opportunity_id": result.opportunity_id,
            "query": query,
        },
        ensure_ascii=False,
    )
    db.set_meta(_source_key(source.id), searched)
    db.set_meta(_query_key(query), searched)
    if result.opportunity_id is not None:
        db.set_meta(_result_key(result.opportunity_id), searched)
    return AutoResearchOutcome(
        triggered=True,
        reason="searched",
        source_opportunity_id=source.id,
        query=query,
        opportunity_id=result.opportunity_id,
        search=result,
        daily_count=count,
    )
