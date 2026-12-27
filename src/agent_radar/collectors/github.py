"""Read-only GitHub collector with allowlisted repositories and bounded retries."""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import httpx

from ..config import AppConfig, GitHubCollectorConfig
from ..models import Observation
from ..privacy import redact_data, redact_text
from ..util import canonical_json, parse_iso, sha256_text, stable_id, to_iso
from .base import CollectionBatch, CollectionChunk, Collector


class GitHubError(Exception):
    """Sanitized GitHub transport error (never contains a token or response body)."""


class GitHubCollector(Collector):
    source_type = "github"

    def __init__(
        self,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._transport = transport
        self._sleep = sleep
        self._clock = clock

    def collect(
        self,
        cursors: dict[str, dict[str, Any]],
        config: AppConfig,
        now: datetime,
    ) -> CollectionBatch:
        gh = config.collectors.github
        batch = CollectionBatch(source_type=self.source_type)
        if not gh.enabled:
            return batch
        token = os.environ.get(gh.token_env) or None
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "agent-radar/0.1",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        client_kwargs: dict[str, Any] = {
            "base_url": gh.api_base_url,
            "headers": headers,
            "timeout": gh.timeout_seconds,
            "follow_redirects": False,
        }
        if self._transport is not None:
            client_kwargs["transport"] = self._transport
        with httpx.Client(**client_kwargs) as client:
            for repo in gh.repos:
                self._collect_repo(client, repo, cursors, config, now, batch, gh)
        return batch

    def _collect_repo(
        self,
        client: httpx.Client,
        repo: str,
        cursors: dict[str, dict[str, Any]],
        config: AppConfig,
        now: datetime,
        batch: CollectionBatch,
        gh: GitHubCollectorConfig,
    ) -> None:
        try:
            repo_data = self._request(client, f"/repos/{repo}", None, gh)
        except GitHubError as exc:
            batch.errors.append(f"github {repo}: {exc}")
            return
        if not isinstance(repo_data, dict):
            batch.errors.append(f"github {repo}: repository response is not an object")
            return
        repo_obs = self._repo_observation(repo, repo_data, config, now)
        if repo_obs:
            batch.chunks.append(CollectionChunk(observations=[repo_obs], cursor_key=repo, cursor=None))

        cursor = cursors.get(repo) or {}
        since = cursor.get("since") if isinstance(cursor, dict) else None
        if not isinstance(since, str) or not since:
            since = to_iso(now - timedelta(days=gh.since_days)) or ""
        page = 1
        while page <= gh.max_pages:
            params = {
                "state": "all",
                "sort": "updated",
                "direction": "asc",
                "per_page": gh.per_page,
                "page": page,
                "since": since,
            }
            try:
                items = self._request(client, f"/repos/{repo}/issues", params, gh)
            except GitHubError as exc:
                batch.errors.append(f"github {repo} page {page}: {exc}")
                break
            if not isinstance(items, list):
                batch.errors.append(f"github {repo} page {page}: issues response is not a list")
                break
            observations: list[Observation] = []
            page_warnings: list[str] = []
            max_updated = since
            for item in items:
                if not isinstance(item, dict):
                    page_warnings.append(f"github {repo} page {page}: skipped non-object item")
                    continue
                updated_at = item.get("updated_at")
                if isinstance(updated_at, str) and updated_at > max_updated:
                    max_updated = updated_at
                observation = self._issue_observation(repo, item, config, now, page_warnings)
                if observation:
                    observations.append(observation)
            batch.chunks.append(
                CollectionChunk(
                    observations=observations,
                    cursor_key=repo,
                    cursor={"since": max_updated},
                    warnings=page_warnings,
                )
            )
            since = max_updated
            if len(items) < gh.per_page:
                break
            page += 1

    def _request(
        self,
        client: httpx.Client,
        path: str,
        params: dict[str, Any] | None,
        gh: GitHubCollectorConfig,
    ) -> Any:
        retries = gh.max_retries
        for attempt in range(retries + 1):
            try:
                response = client.get(path, params=params)
            except httpx.HTTPError as exc:
                if attempt < retries:
                    self._sleep(self._backoff(attempt, gh))
                    continue
                raise GitHubError(f"network error on GET {path}: {type(exc).__name__}") from exc
            if response.status_code == 200:
                try:
                    return response.json()
                except ValueError as exc:
                    raise GitHubError(f"invalid JSON from GET {path}") from exc
            if response.status_code == 401:
                raise GitHubError(f"HTTP 401 for GET {path} (authentication failed)")
            if response.status_code == 403:
                wait = _rate_limit_wait(response, self._clock())
                if wait is not None and attempt < retries:
                    self._sleep(max(0.0, min(wait, gh.retry_max_seconds)))
                    continue
                raise GitHubError(f"HTTP 403 for GET {path}")
            if response.status_code == 429:
                if attempt < retries:
                    wait = _retry_after(response)
                    self._sleep(
                        max(0.0, min(wait, gh.retry_max_seconds))
                        if wait is not None
                        else self._backoff(attempt, gh)
                    )
                    continue
                raise GitHubError(f"HTTP 429 for GET {path}")
            if response.status_code >= 500 and attempt < retries:
                self._sleep(self._backoff(attempt, gh))
                continue
            raise GitHubError(f"HTTP {response.status_code} for GET {path}")
        raise GitHubError(f"GET {path} failed after retries")

    @staticmethod
    def _backoff(attempt: int, gh: GitHubCollectorConfig) -> float:
        return min(gh.retry_base_seconds * (2**attempt), gh.retry_max_seconds)

    def _repo_observation(
        self,
        repo: str,
        data: dict[str, Any],
        config: AppConfig,
        now: datetime,
    ) -> Observation | None:
        full_name = str(data.get("full_name") or repo)
        description = str(data.get("description") or "")
        topics = data.get("topics") if isinstance(data.get("topics"), list) else []
        language = data.get("language")
        text_parts = [full_name]
        if description:
            text_parts.append(description)
        if topics:
            text_parts.append("Topics: " + ", ".join(str(topic) for topic in topics))
        if language:
            text_parts.append(f"Language: {language}")
        metadata = {
            "repo": repo,
            "kind": "repo",
            "locator": f"github:{repo}",
            "url": data.get("html_url"),
            "default_branch": data.get("default_branch"),
            "language": language,
            "topics": topics,
            "updated_at": data.get("updated_at"),
            "title": full_name,
        }
        return self._make_observation(
            source_id=repo,
            source_uri=data.get("html_url"),
            occurred_at=parse_iso(data.get("updated_at")),
            text="\n".join(text_parts),
            metadata=metadata,
            config=config,
            now=now,
            hash_metadata={"kind": "repo", "updated_at": data.get("updated_at"), "topics": topics},
        )

    def _issue_observation(
        self,
        repo: str,
        item: dict[str, Any],
        config: AppConfig,
        now: datetime,
        warnings: list[str],
    ) -> Observation | None:
        gh = config.collectors.github
        number = item.get("number")
        title = item.get("title")
        if not isinstance(number, int) or not isinstance(title, str) or not title.strip():
            warnings.append(f"github {repo}: skipped item without number/title")
            return None
        is_pr = item.get("pull_request") is not None
        if is_pr and not gh.include_prs:
            return None
        if not is_pr and not gh.include_issues:
            return None
        kind = "pull_request" if is_pr else "issue"
        labels: list[str] = []
        if isinstance(item.get("labels"), list):
            for label in item["labels"]:
                if isinstance(label, dict) and isinstance(label.get("name"), str):
                    labels.append(label["name"])
        body = item.get("body") if isinstance(item.get("body"), str) else ""
        text = title.strip() + ("\n\n" + body if body else "")
        source_id = f"{repo}#{'pull' if is_pr else 'issue'}:{number}"
        metadata = {
            "repo": repo,
            "kind": kind,
            "number": number,
            "state": item.get("state"),
            "locator": f"github:{repo}#{'pull' if is_pr else 'issue'}:{number}",
            "url": item.get("html_url"),
            "labels": labels,
            "updated_at": item.get("updated_at"),
            "created_at": item.get("created_at"),
            "title": title.strip(),
        }
        occurred_at = parse_iso(item.get("created_at")) or parse_iso(item.get("updated_at"))
        return self._make_observation(
            source_id=source_id,
            source_uri=item.get("html_url"),
            occurred_at=occurred_at,
            text=text,
            metadata=metadata,
            config=config,
            now=now,
            hash_metadata={
                "kind": kind,
                "number": number,
                "state": item.get("state"),
                "labels": labels,
                "updated_at": item.get("updated_at"),
            },
        )

    def _make_observation(
        self,
        *,
        source_id: str,
        source_uri: Any,
        occurred_at: datetime | None,
        text: str,
        metadata: dict[str, Any],
        config: AppConfig,
        now: datetime,
        hash_metadata: dict[str, Any],
    ) -> Observation | None:
        redacted_text, _ = redact_text(text, config.privacy)
        if not redacted_text.strip():
            return None
        redacted_meta, _ = redact_data(metadata, config.privacy)
        content_hash = sha256_text(redacted_text + canonical_json(hash_metadata))
        return Observation(
            id=stable_id("obs", self.source_type, source_id),
            source_type=self.source_type,
            source_id=source_id,
            source_uri=str(source_uri) if source_uri else None,
            occurred_at=occurred_at,
            collected_at=now,
            content_hash=content_hash,
            text_redacted=redacted_text,
            metadata=redacted_meta,
            sensitivity="normal",
            active=True,
        )


def _retry_after(response: httpx.Response) -> float | None:
    raw = response.headers.get("retry-after")
    if raw is None:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _rate_limit_wait(response: httpx.Response, now: float) -> float | None:
    retry_after = _retry_after(response)
    if retry_after is not None:
        return retry_after
    remaining = response.headers.get("x-ratelimit-remaining")
    reset = response.headers.get("x-ratelimit-reset")
    if remaining == "0" and reset:
        try:
            return max(0.0, float(reset) - now)
        except ValueError:
            return None
    return None
