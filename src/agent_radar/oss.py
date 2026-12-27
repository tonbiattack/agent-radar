"""Read-only public GitHub OSS discovery (issue #11)."""

from __future__ import annotations

import base64
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from .analysis.validation import ValidatedProposal
from .config import AppConfig
from .models import Category, Evidence, Observation, Opportunity, ProposedOpportunity
from .privacy import redact_data, redact_text
from .ranking.dedupe import find_similar, make_fingerprint
from .ranking.service import ApplyStats, apply_proposals
from .storage import Database
from .util import sha256_text, stable_id, truncate_text

SLEEP: Callable[[float], None] = time.sleep
CLOCK: Callable[[], float] = time.time


class OSSDiscoveryError(Exception):
    """Raised when the public GitHub search cannot be completed."""


@dataclass
class OSSSearchOutcome:
    query: str
    candidates: list[dict[str, Any]]
    report: str
    observations: list[Observation] = field(default_factory=list)
    stats: ApplyStats = field(default_factory=ApplyStats)
    opportunity_id: str | None = None


def _headers(config: AppConfig) -> dict[str, str]:
    token = os.environ.get(config.collectors.oss.token_env)
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _backoff(config: AppConfig, attempt: int) -> float:
    oss = config.collectors.oss
    return min(oss.retry_base_seconds * (2**attempt), oss.retry_max_seconds)


def _rate_limit_wait(response: httpx.Response, config: AppConfig, clock: Callable[[], float]) -> float | None:
    oss = config.collectors.oss
    retry_after = response.headers.get("retry-after")
    if retry_after is not None:
        try:
            return min(max(0.0, float(retry_after)), oss.retry_max_seconds)
        except ValueError:
            pass
    remaining = response.headers.get("x-ratelimit-remaining")
    if remaining is None or remaining == "0":
        reset = response.headers.get("x-ratelimit-reset")
        if reset is not None:
            try:
                return min(max(0.0, float(reset) - clock()), oss.retry_max_seconds)
            except ValueError:
                pass
    return None


def _request(
    client: httpx.Client,
    config: AppConfig,
    path: str,
    *,
    params: dict[str, Any] | None,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
    allow_404: bool = False,
) -> Any | None:
    oss = config.collectors.oss
    for attempt in range(oss.max_retries + 1):
        try:
            response = client.get(path, params=params)
        except httpx.HTTPError as exc:
            if attempt < oss.max_retries:
                sleep(_backoff(config, attempt))
                continue
            raise OSSDiscoveryError(f"GitHub API request failed for {path}: {exc}") from exc
        if response.status_code == 200:
            try:
                return response.json()
            except ValueError as exc:
                raise OSSDiscoveryError(f"GitHub API returned invalid JSON for {path}") from exc
        if response.status_code == 404 and allow_404:
            return None
        if response.status_code in (403, 429):
            wait = _rate_limit_wait(response, config, clock)
            if wait is not None and attempt < oss.max_retries:
                sleep(wait)
                continue
            raise OSSDiscoveryError(
                f"GitHub API returned {response.status_code} for {path}: rate limited or permission denied"
            )
        if response.status_code >= 500 and attempt < oss.max_retries:
            sleep(_backoff(config, attempt))
            continue
        raise OSSDiscoveryError(f"GitHub API returned {response.status_code} for {path}")
    raise OSSDiscoveryError(f"GitHub API failed for {path}")


def _text(value: Any, fallback: str = "") -> str:
    return value if isinstance(value, str) else fallback


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _readme(
    client: httpx.Client,
    config: AppConfig,
    full_name: str,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> tuple[bool | None, str | None, str | None]:
    data = _request(
        client,
        config,
        f"/repos/{full_name}/readme",
        params=None,
        sleep=sleep,
        clock=clock,
        allow_404=True,
    )
    if data is None:
        return False, None, None
    if not isinstance(data, dict):
        return None, None, "README response was not an object"
    content = data.get("content")
    encoding = data.get("encoding")
    if not isinstance(content, str):
        return None, None, "README response did not include content"
    try:
        raw = base64.b64decode(content) if encoding == "base64" else content.encode("utf-8")
        excerpt = truncate_text(raw.decode("utf-8", errors="replace"), 280)
    except (ValueError, TypeError):
        return None, None, "README content could not be decoded"
    return True, excerpt, None


def _open_issues(
    client: httpx.Client,
    config: AppConfig,
    full_name: str,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> tuple[list[str] | None, str | None]:
    data = _request(
        client,
        config,
        f"/repos/{full_name}/issues",
        params={"state": "open", "sort": "updated", "direction": "desc", "per_page": 3},
        sleep=sleep,
        clock=clock,
    )
    if not isinstance(data, list):
        return None, "issues response was not a list"
    titles: list[str] = []
    for item in data:
        if not isinstance(item, dict) or "pull_request" in item:
            continue
        title = _text(item.get("title")).strip()
        if title:
            titles.append(title)
        if len(titles) >= 3:
            break
    return titles, None


def _candidate(item: dict[str, Any]) -> dict[str, Any] | None:
    full_name = _text(item.get("full_name")).strip()
    url = _text(item.get("html_url")).strip()
    if not full_name or not url.startswith(("https://", "http://")):
        return None
    license_value = item.get("license")
    if isinstance(license_value, dict):
        spdx = license_value.get("spdx_id") or license_value.get("key")
    else:
        spdx = None
    topics = item.get("topics")
    return {
        "full_name": full_name,
        "url": url,
        "description": _text(item.get("description")),
        "language": _text(item.get("language")),
        "license": _text(spdx, "unknown"),
        "stars": item.get("stargazers_count") if isinstance(item.get("stargazers_count"), int) else 0,
        "forks": item.get("forks_count") if isinstance(item.get("forks_count"), int) else 0,
        "open_issues": item.get("open_issues_count") if isinstance(item.get("open_issues_count"), int) else 0,
        "pushed_at": _text(item.get("pushed_at")),
        "updated_at": _text(item.get("updated_at")),
        "archived": bool(item.get("archived", False)),
        "topics": [str(topic) for topic in topics][:10] if isinstance(topics, list) else [],
        "readme_present": None,
        "readme_excerpt": None,
        "open_issue_titles": None,
        "verification_errors": [],
    }


def _verify(candidate: dict[str, Any], client: httpx.Client, config: AppConfig, sleep, clock) -> None:
    oss = config.collectors.oss
    errors: list[str] = candidate["verification_errors"]
    if oss.verify_readme:
        try:
            present, excerpt, error = _readme(client, config, candidate["full_name"], sleep, clock)
        except OSSDiscoveryError as exc:
            candidate["readme_present"] = None
            errors.append(f"README verification failed: {exc}")
        else:
            candidate["readme_present"] = present
            candidate["readme_excerpt"] = excerpt
            if error:
                errors.append(f"README verification failed: {error}")
    if oss.verify_open_issues:
        try:
            titles, error = _open_issues(client, config, candidate["full_name"], sleep, clock)
        except OSSDiscoveryError as exc:
            candidate["open_issue_titles"] = None
            errors.append(f"open issues verification failed: {exc}")
        else:
            candidate["open_issue_titles"] = titles
            if error:
                errors.append(f"open issues verification failed: {error}")


def search_oss(
    config: AppConfig,
    query: str,
    *,
    limit: int | None = None,
    transport: httpx.BaseTransport | None = None,
    sleep: Callable[[float], None] = SLEEP,
    clock: Callable[[], float] = CLOCK,
) -> list[dict[str, Any]]:
    """Search public GitHub repositories and verify README/open issues (GET only)."""
    query = query.strip()
    if not query:
        raise ValueError("search query must not be empty")
    oss = config.collectors.oss
    page_size = oss.limit if limit is None else limit
    if not 1 <= page_size <= 10:
        raise ValueError("limit must be between 1 and 10")
    headers = _headers(config)
    with httpx.Client(
        base_url=oss.api_base_url,
        headers=headers,
        timeout=oss.timeout_seconds,
        transport=transport,
    ) as client:
        data = _request(
            client,
            config,
            "/search/repositories",
            params={"q": query, "per_page": page_size, "page": 1},
            sleep=sleep,
            clock=clock,
        )
        if not isinstance(data, dict):
            raise OSSDiscoveryError("GitHub search response was not an object")
        items = data.get("items")
        if not isinstance(items, list):
            raise OSSDiscoveryError("GitHub search response did not include items")
        candidates = [c for item in items if isinstance(item, dict) if (c := _candidate(item)) is not None]
        candidates = candidates[:page_size]
        for candidate in candidates:
            _verify(candidate, client, config, sleep, clock)
        redacted, _counts = redact_data(candidates, config.privacy)
        return redacted


def _cell(value: Any) -> str:
    text = _text(str(value), "").replace("|", "\\|").replace("\r", " ").replace("\n", " ")
    return text.strip() or "-"


def _report(query: str, candidates: list[dict[str, Any]]) -> str:
    lines = [f"## OSS search: {query}", ""]
    if not candidates:
        lines.append("No repositories found.")
        lines.extend(["", "No external issue or PR was created."])
        return "\n".join(lines)
    lines.extend(
        [
            "| Repository | License | Last push | Archived | README | Open issues |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
    )
    for candidate in candidates:
        readme = candidate["readme_present"]
        readme_text = "unknown" if readme is None else ("yes" if readme else "no")
        if candidate["readme_excerpt"]:
            readme_text += f": {truncate_text(candidate['readme_excerpt'], 80)}"
        issues = candidate["open_issue_titles"]
        issues_text = "unknown" if issues is None else ("; ".join(issues) if issues else "none")
        lines.append(
            "| "
            + " | ".join(
                [
                    f"[{_cell(candidate['full_name'])}]({candidate['url']})",
                    _cell(candidate["license"]),
                    _cell(candidate["pushed_at"]),
                    "yes" if candidate["archived"] else "no",
                    _cell(readme_text),
                    _cell(issues_text),
                ]
            )
            + " |"
        )
    for candidate in candidates:
        if candidate["verification_errors"]:
            lines.append(f"- {candidate['full_name']}: " + "; ".join(candidate["verification_errors"]))
    lines.extend(
        [
            "",
            "Verification used read-only public GitHub API GET requests. "
            "Stars are shown only as one signal; archived status, last push, license, README "
            "and open issues were compared.",
            "No external issue or PR was created.",
        ]
    )
    return "\n".join(lines)


def _confidence(candidates: list[dict[str, Any]], now: datetime) -> float:
    if not candidates:
        return 0.3
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    score = 0.55
    if any(candidate["readme_present"] for candidate in candidates):
        score += 0.1
    recent_cutoff = now - timedelta(days=365)
    if any(
        not candidate["archived"]
        and (pushed := _parse_time(candidate["pushed_at"])) is not None
        and pushed >= recent_cutoff
        for candidate in candidates
    ):
        score += 0.1
    if any(candidate["license"] not in ("", "unknown", "NOASSERTION") for candidate in candidates):
        score += 0.05
    return min(0.85, round(score, 2))


def _observation(query: str, candidate: dict[str, Any], now: datetime, config: AppConfig) -> Observation:
    source_id = f"{sha256_text(query)[:12]}:{candidate['full_name']}"
    lines = [
        f"Repository: {candidate['full_name']}",
        f"URL: {candidate['url']}",
        f"Description: {candidate['description'] or '(none)'}",
        f"Language: {candidate['language'] or 'unknown'}",
        f"License: {candidate['license']}",
        f"Archived: {'yes' if candidate['archived'] else 'no'}",
        f"Last push: {candidate['pushed_at'] or 'unknown'}",
        f"Stars: {candidate['stars']}",
        f"README verified: {candidate['readme_present']}",
        f"README excerpt: {candidate['readme_excerpt'] or '(none)'}",
        "Open issues sampled: "
        + (
            "unknown"
            if candidate["open_issue_titles"] is None
            else ("; ".join(candidate["open_issue_titles"]) or "(none)")
        ),
    ]
    if candidate["verification_errors"]:
        lines.append("Verification errors: " + "; ".join(candidate["verification_errors"]))
    text, _ = redact_text("\n".join(lines), config.privacy)
    metadata, _ = redact_data(
        {
            "query": query,
            "provider": "github_search",
            "repo": candidate["full_name"],
            "url": candidate["url"],
            "license": candidate["license"],
            "pushed_at": candidate["pushed_at"],
            "archived": candidate["archived"],
            "readme_present": candidate["readme_present"],
            "open_issue_titles": candidate["open_issue_titles"],
        },
        config.privacy,
    )
    return Observation(
        id=stable_id("obs", "oss_search", source_id),
        source_type="oss_search",
        source_id=source_id,
        source_uri=candidate["url"],
        occurred_at=_parse_time(candidate["pushed_at"]),
        collected_at=now,
        content_hash=sha256_text(text),
        text_redacted=text,
        metadata=metadata,
        sensitivity="normal",
        active=True,
    )


def _proposal(
    query: str,
    candidates: list[dict[str, Any]],
    evidence: list[Evidence],
    now: datetime,
    problem: str | None,
    config: AppConfig,
    source: Opportunity | None = None,
) -> ProposedOpportunity:
    report, _counts = redact_text(_report(query, candidates), config.privacy)
    title, _counts = redact_text(truncate_text(f"OSS候補の比較: {query}", 300), config.privacy)
    problem_text, _counts = redact_text(
        truncate_text(problem if problem else f"{query} に活用できる公開OSSを比較する", 4000),
        config.privacy,
    )
    relation = ""
    if source is not None:
        source_title, _counts = redact_text(source.title, config.privacy)
        relation = f"関連する既存機会: {source.id} ({truncate_text(source_title, 120)})。\n"
    return ProposedOpportunity(
        category=Category.oss_discovery,
        title=title,
        problem=problem_text,
        proposal=truncate_text(report, 4000),
        rationale=(
            relation + "GitHub Search API で実在URLを確認し、ライセンス・最終更新・アーカイブ・"
            "README・open issueを読み取り専用で比較した。星数だけで判断しない。"
        ),
        next_action=(
            "README と open issue を確認し、ライセンス・メンテナンス状況・導入コストを比較する。"
            "必要なら手動で貢献先を決める。外部Issue/PRは作成しない。"
        ),
        evidence_ids=[item.observation_id for item in evidence],
        confidence=_confidence(candidates, now),
        impact=0.6,
        relevance=0.7,
        effort=0.5,
        novelty=0.5,
    )


def run_oss_search(
    db: Database,
    config: AppConfig,
    query: str,
    now: datetime,
    *,
    source_opportunity_id: str | None = None,
    limit: int | None = None,
    transport: httpx.BaseTransport | None = None,
    sleep: Callable[[float], None] = SLEEP,
    clock: Callable[[], float] = CLOCK,
    save: bool = True,
) -> OSSSearchOutcome:
    """Search OSS candidates and optionally create/update an opportunity."""
    problem: str | None = None
    source: Opportunity | None = None
    if source_opportunity_id is not None:
        source = db.get_opportunity(source_opportunity_id)
        if source is None:
            raise ValueError(f"unknown opportunity: {source_opportunity_id}")
        query = query.strip() or source.title
        problem = truncate_text(f"既存の機会 {source.id} の課題: {source.problem}", 3500)
    query = query.strip()
    candidates = search_oss(config, query, limit=limit, transport=transport, sleep=sleep, clock=clock)
    safe_query, _counts = redact_text(query, config.privacy)
    safe_report, _counts = redact_text(_report(safe_query, candidates), config.privacy)
    outcome = OSSSearchOutcome(query=safe_query, candidates=candidates, report=safe_report)
    if not save or not candidates:
        return outcome

    observations: list[Observation] = []
    evidence: list[Evidence] = []
    for candidate in candidates:
        observation = _observation(query, candidate, now, config)
        db.upsert_observation(observation)
        observations.append(observation)
        evidence.append(
            Evidence(
                observation_id=observation.id,
                locator=f"oss:{candidate['full_name']}",
                quote=truncate_text(observation.text_redacted, 240),
                content_hash=observation.content_hash,
            )
        )
    proposal = _proposal(safe_query, candidates, evidence, now, problem, config, source)
    validated = ValidatedProposal(proposal=proposal, evidence=evidence)
    stats = apply_proposals(db, config, [validated], now)
    if stats.below_threshold:
        outcome.stats = stats
        return outcome
    source_ids = [observation.source_id for observation in observations]
    fingerprint = make_fingerprint(proposal.category, proposal.problem, source_ids)
    existing = db.find_by_fingerprint(fingerprint)
    if existing is None:
        existing = find_similar(
            db.list_opportunities(include_invalid=True),
            category=proposal.category,
            title=proposal.title,
            problem=proposal.problem,
            threshold=config.analysis.similarity_threshold,
            evidence_observation_ids={item.observation_id for item in evidence},
        )
    outcome.observations = observations
    outcome.stats = stats
    outcome.opportunity_id = existing.id if existing is not None else None
    return outcome
