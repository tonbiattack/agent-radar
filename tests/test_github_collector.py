from __future__ import annotations

from datetime import datetime
from pathlib import Path

import httpx

from agent_radar.collectors.github import GitHubCollector
from agent_radar.config import AppConfig


def _config(tmp_path: Path) -> AppConfig:
    return AppConfig.model_validate(
        {
            "collectors": {
                "local": {"enabled": False},
                "github": {
                    "enabled": True,
                    "repos": ["owner/repo"],
                    "token_env": "TEST_GITHUB_TOKEN",
                    "per_page": 2,
                    "max_pages": 2,
                    "max_retries": 1,
                },
            }
        }
    )


def test_github_collector_paginates_and_uses_token(
    monkeypatch,
    tmp_path: Path,
    now: datetime,
) -> None:
    monkeypatch.setenv("TEST_GITHUB_TOKEN", "secret-token")
    seen_headers: list[str] = []
    seen_pages: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(request.headers.get("authorization", ""))
        if request.url.path == "/repos/owner/repo":
            return httpx.Response(
                200,
                json={
                    "full_name": "owner/repo",
                    "description": "A useful repository",
                    "topics": ["automation"],
                    "language": "Python",
                    "html_url": "https://github.com/owner/repo",
                    "default_branch": "main",
                    "updated_at": "2026-01-10T00:00:00Z",
                },
            )
        if request.url.path == "/repos/owner/repo/issues":
            page = request.url.params.get("page")
            seen_pages.append(page)
            if page == "1":
                return httpx.Response(
                    200,
                    json=[
                        {
                            "number": 1,
                            "title": "Automate invoices",
                            "body": "This is repetitive manual work.",
                            "state": "open",
                            "labels": [{"name": "automation"}],
                            "updated_at": "2026-01-11T00:00:00Z",
                            "created_at": "2026-01-01T00:00:00Z",
                        },
                        {
                            "number": 2,
                            "title": "Improve CI",
                            "body": "The test pipeline is slow.",
                            "state": "closed",
                            "labels": [],
                            "updated_at": "2026-01-12T00:00:00Z",
                            "created_at": "2026-01-02T00:00:00Z",
                        },
                    ],
                )
            return httpx.Response(
                200,
                json=[
                    {
                        "number": 3,
                        "title": "Refactor parser",
                        "body": "Pull request body",
                        "state": "open",
                        "labels": [],
                        "pull_request": {"url": "https://api.github.com/pull/3"},
                        "updated_at": "2026-01-13T00:00:00Z",
                        "created_at": "2026-01-03T00:00:00Z",
                    }
                ],
            )
        raise AssertionError(f"unexpected path: {request.url.path}")

    collector = GitHubCollector(transport=httpx.MockTransport(handler))
    batch = collector.collect({}, _config(tmp_path), now)

    assert batch.errors == []
    assert seen_pages == ["1", "2"]
    assert all(value == "Bearer secret-token" for value in seen_headers)
    observations = [obs for chunk in batch.chunks for obs in chunk.observations]
    assert len(observations) == 4
    kinds = sorted(obs.metadata["kind"] for obs in observations)
    assert kinds == ["issue", "issue", "pull_request", "repo"]
    cursors = [chunk.cursor for chunk in batch.chunks if chunk.cursor]
    assert cursors[-1] == {"since": "2026-01-13T00:00:00Z"}


def test_github_collector_retries_rate_limit_without_leaking_token(
    monkeypatch,
    tmp_path: Path,
    now: datetime,
) -> None:
    monkeypatch.setenv("TEST_GITHUB_TOKEN", "secret-token")
    sleeps: list[float] = []
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        if request.url.path == "/repos/owner/repo":
            attempts += 1
            if attempts == 1:
                return httpx.Response(
                    403,
                    headers={
                        "X-RateLimit-Remaining": "0",
                        "X-RateLimit-Reset": str(int(now.timestamp()) + 5),
                    },
                )
            return httpx.Response(
                200,
                json={
                    "full_name": "owner/repo",
                    "description": "",
                    "updated_at": "2026-01-10T00:00:00Z",
                },
            )
        return httpx.Response(200, json=[])

    collector = GitHubCollector(
        transport=httpx.MockTransport(handler),
        sleep=sleeps.append,
        clock=lambda: now.timestamp(),
    )
    batch = collector.collect({}, _config(tmp_path), now)

    assert batch.errors == []
    assert attempts == 2
    assert sleeps == [5.0]
    assert all("secret-token" not in error for error in batch.errors)
