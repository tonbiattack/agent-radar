"""Issues #2 and #3: local and GitHub collectors."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from agent_radar.collectors.github import GitHubCollector
from agent_radar.config import AppConfig
from agent_radar.privacy import is_within_root
from agent_radar.service import collect_sources
from agent_radar.storage import Database


def local_config(root: Path, **overrides: Any) -> AppConfig:
    local: dict[str, Any] = {
        "enabled": True,
        "roots": [{"path": str(root), "sensitivity": "normal"}],
    }
    local.update(overrides)
    return AppConfig.model_validate(
        {
            "general": {"timezone": "UTC"},
            "collectors": {"local": local, "github": {"enabled": False}},
        }
    )


def github_config(**overrides: Any) -> AppConfig:
    github: dict[str, Any] = {
        "enabled": True,
        "repos": ["owner/repo"],
        "per_page": 2,
        "max_pages": 3,
        "max_retries": 1,
        "retry_base_seconds": 0.0,
        "retry_max_seconds": 0.0,
    }
    github.update(overrides)
    return AppConfig.model_validate(
        {
            "general": {"timezone": "UTC"},
            "collectors": {"local": {"enabled": False}, "github": github},
        }
    )


def test_local_collector_reads_markdown_and_jsonl(db: Database, tmp_path: Path, now: datetime) -> None:
    root = tmp_path / "notes"
    root.mkdir()
    (root / "a.md").write_text("# 作業ログ\n毎回の手作業を自動化したい。\n", encoding="utf-8")
    (root / "b.jsonl").write_text(
        json.dumps(
            {
                "source_id": "memo-1",
                "text": "手作業の自動化が面倒",
                "occurred_at": "2026-01-10T00:00:00Z",
                "source_uri": "notes://memo-1",
                "tags": ["automation"],
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    config = local_config(root)

    outcome = collect_sources(db, config, now)

    assert outcome.source_status["local"]["ok"] is True
    assert outcome.observation_count == 2
    observations = db.list_observations(active_only=True)
    assert len(observations) == 2
    formats = {obs.metadata.get("format") for obs in observations}
    assert formats == {"markdown", "jsonl"}
    jsonl = next(obs for obs in observations if obs.metadata.get("format") == "jsonl")
    assert jsonl.occurred_at == datetime(2026, 1, 10, tzinfo=UTC)
    assert jsonl.source_uri == "notes://memo-1"
    assert jsonl.metadata["tags"] == ["automation"]


def test_local_collector_is_idempotent_and_tracks_updates(
    db: Database, tmp_path: Path, now: datetime
) -> None:
    root = tmp_path / "notes"
    root.mkdir()
    path = root / "a.md"
    path.write_text("# 作業ログ\n毎回の手作業を自動化したい。\n", encoding="utf-8")
    config = local_config(root)

    first = collect_sources(db, config, now)
    assert first.observation_count == 1
    before = db.list_observations(active_only=True)
    assert len(before) == 1
    old_id = before[0].id

    second = collect_sources(db, config, now)
    assert second.observation_count == 0
    assert db.count("observations") == 1

    path.write_text("# 作業ログ\n毎回の手作業を自動化した。\n", encoding="utf-8")
    later = datetime(2026, 1, 16, 12, 0, tzinfo=UTC)
    third = collect_sources(db, config, later)
    assert third.observation_count == 1
    after = db.list_observations(active_only=True)
    assert len(after) == 1
    assert after[0].id == old_id
    assert after[0].text_redacted.endswith("自動化した。")
    assert after[0].collected_at == later


def test_local_collector_deactivates_removed_sections(db: Database, tmp_path: Path, now: datetime) -> None:
    root = tmp_path / "notes"
    root.mkdir()
    path = root / "a.md"
    path.write_text("# 旧見出し\n古い内容\n", encoding="utf-8")
    config = local_config(root)
    collect_sources(db, config, now)
    old = db.list_observations(active_only=True)
    assert len(old) == 1
    old_id = old[0].id

    path.write_text("# 新見出し\n新しい内容\n", encoding="utf-8")
    collect_sources(db, config, now)
    assert db.count("observations") == 2
    assert db.get_observation(old_id) is not None
    assert db.get_observation(old_id).active is False  # type: ignore[union-attr]
    active = db.list_observations(active_only=True)
    assert len(active) == 1
    assert "新しい内容" in active[0].text_redacted


def test_local_collector_handles_invalid_binary_and_secret_files(
    db: Database, tmp_path: Path, now: datetime
) -> None:
    root = tmp_path / "notes"
    root.mkdir()
    (root / "good.jsonl").write_text(
        '{"source_id":"ok","text":"手作業の自動化"}\n{not json}\n', encoding="utf-8"
    )
    (root / "binary.md").write_bytes(b"# binary\n\x00secret")
    (root / "id_rsa.md").write_text("api_key=ghp_abcdefghijklmnopqrstuvwxyz0123456789", encoding="utf-8")
    (root / "ignored.md").write_text("ignore me", encoding="utf-8")
    config = local_config(root, exclude_globs=["ignored.md"])

    outcome = collect_sources(db, config, now)

    assert outcome.source_status["local"]["ok"] is True
    warnings = "\n".join(outcome.source_status["local"]["warnings"])
    assert "invalid JSONL" in warnings
    assert "skipped binary file" in warnings
    observations = db.list_observations(active_only=True)
    assert len(observations) == 1
    assert observations[0].metadata["path"] == "good.jsonl"
    assert "ghp_" not in json.dumps(observations[0].model_dump(mode="json"), ensure_ascii=False)


def test_local_collector_does_not_follow_symlink_outside_root(
    db: Database, tmp_path: Path, now: datetime
) -> None:
    root = tmp_path / "notes"
    root.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("# outside\nsecret", encoding="utf-8")
    link = root / "link.md"
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation is not permitted on this platform")
    assert not is_within_root(link, root)

    config = local_config(root)
    outcome = collect_sources(db, config, now)

    assert db.count("observations") == 0
    assert "symlink" in "\n".join(outcome.source_status["local"]["warnings"])


def test_sensitive_source_requires_explicit_allowance(db: Database, tmp_path: Path, now: datetime) -> None:
    root = tmp_path / "private"
    root.mkdir()
    (root / "a.md").write_text("# メモ\n秘密の自動化メモ\n", encoding="utf-8")
    payload = {
        "general": {"timezone": "UTC"},
        "collectors": {
            "local": {
                "enabled": True,
                "roots": [{"path": str(root), "sensitivity": "sensitive"}],
            },
            "github": {"enabled": False},
        },
    }
    blocked = AppConfig.model_validate(payload)
    outcome = collect_sources(db, blocked, now)
    assert outcome.observation_count == 0
    assert "sensitive" in "\n".join(outcome.source_status["local"]["warnings"])

    payload["privacy"] = {"allow_sensitive_sources": True}
    allowed = AppConfig.model_validate(payload)
    outcome = collect_sources(db, allowed, now)
    assert outcome.observation_count == 1
    observation = db.list_observations(active_only=True)[0]
    assert observation.sensitivity == "sensitive"


def test_default_excludes_sensitive_work_and_health_files(
    db: Database, tmp_path: Path, now: datetime
) -> None:
    root = tmp_path / "notes"
    root.mkdir()
    for name in ("health.md", "finance.md", "勤務先.md", "normal.md"):
        (root / name).write_text(f"# {name}\n通常の自動化メモ\n", encoding="utf-8")

    outcome = collect_sources(db, local_config(root), now)
    paths = {item.metadata["path"] for item in db.list_observations(active_only=True)}
    assert outcome.observation_count == 1
    assert paths == {"normal.md"}

    override = collect_sources(db, local_config(root, exclude_globs=[]), now)
    assert override.observation_count == 3
    assert {item.metadata["path"] for item in db.list_observations(active_only=True)} == {
        "health.md",
        "finance.md",
        "勤務先.md",
        "normal.md",
    }


def test_github_collector_first_and_incremental_sync(
    db: Database, now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = "ghp_" + "a" * 36
    monkeypatch.setenv("GITHUB_TOKEN", token)
    requests: list[tuple[str, str, dict[str, Any]]] = []

    issue_1 = {
        "number": 1,
        "title": "Bug in automation",
        "body": f"contact alice@example.com and token {token}",
        "state": "open",
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-10T00:00:00Z",
        "html_url": "https://github.com/owner/repo/issues/1",
        "labels": [{"name": "bug"}],
    }
    pr_2 = {
        "number": 2,
        "title": "Fix automation",
        "body": "pull request body",
        "state": "open",
        "created_at": "2026-01-02T00:00:00Z",
        "updated_at": "2026-01-11T00:00:00Z",
        "html_url": "https://github.com/owner/repo/pull/2",
        "pull_request": {"url": "https://api.github.com/repos/owner/repo/pulls/2"},
        "labels": [],
    }
    issue_3 = {
        "number": 3,
        "title": "Another issue",
        "body": "third",
        "state": "open",
        "created_at": "2026-01-03T00:00:00Z",
        "updated_at": "2026-01-12T00:00:00Z",
        "html_url": "https://github.com/owner/repo/issues/3",
        "labels": [],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        requests.append((request.method, request.url.path, params))
        if request.url.path == "/repos/owner/repo":
            return httpx.Response(
                200,
                json={
                    "full_name": "owner/repo",
                    "description": "Automation experiments",
                    "topics": ["automation"],
                    "language": "Python",
                    "html_url": "https://github.com/owner/repo",
                    "updated_at": "2026-01-12T00:00:00Z",
                },
            )
        if request.url.path == "/repos/owner/repo/issues":
            page = params.get("page")
            if page == "1":
                return httpx.Response(200, json=[issue_1, pr_2])
            if page == "2":
                return httpx.Response(200, json=[issue_3])
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    collector = GitHubCollector(transport=httpx.MockTransport(handler), sleep=lambda _: None)
    config = github_config()

    first = collect_sources(db, config, now, collectors=[collector])
    assert first.source_status["github"]["ok"] is True
    observations = db.list_observations(active_only=True)
    kinds = {obs.metadata["kind"] for obs in observations}
    assert kinds == {"repo", "issue", "pull_request"}
    assert db.count("observations") == 4
    assert all(method == "GET" for method, _, _ in requests)

    issue = next(obs for obs in observations if obs.metadata.get("kind") == "issue")
    pr = next(obs for obs in observations if obs.metadata.get("kind") == "pull_request")
    assert issue.source_uri == "https://github.com/owner/repo/issues/1"
    assert pr.source_uri == "https://github.com/owner/repo/pull/2"
    assert issue.metadata["url"].endswith("/issues/1")
    assert token not in json.dumps(issue.model_dump(mode="json"), ensure_ascii=False)
    assert "alice@example.com" not in issue.text_redacted
    checkpoints = db.get_checkpoints("github")
    assert checkpoints["owner/repo"]["since"] == "2026-01-12T00:00:00Z"

    requests.clear()
    second = collect_sources(db, config, now, collectors=[collector])
    assert second.source_status["github"]["ok"] is True
    issue_requests = [params for _, path, params in requests if path.endswith("/issues")]
    assert issue_requests
    assert issue_requests[0]["since"] == "2026-01-12T00:00:00Z"
    assert db.count("observations") == 4


def test_github_collector_does_not_advance_checkpoint_on_page_failure(
    db: Database, now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_" + "b" * 36)
    requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        requests.append(params)
        if request.url.path == "/repos/owner/repo":
            return httpx.Response(200, json={"full_name": "owner/repo", "updated_at": "2026-01-01T00:00:00Z"})
        if params.get("page") == "1":
            return httpx.Response(
                200,
                json=[
                    {
                        "number": 1,
                        "title": "issue one",
                        "body": "",
                        "state": "open",
                        "created_at": "2026-01-01T00:00:00Z",
                        "updated_at": "2026-01-09T00:00:00Z",
                        "html_url": "https://github.com/owner/repo/issues/1",
                        "labels": [],
                    },
                    {
                        "number": 2,
                        "title": "issue two",
                        "body": "",
                        "state": "open",
                        "created_at": "2026-01-02T00:00:00Z",
                        "updated_at": "2026-01-10T00:00:00Z",
                        "html_url": "https://github.com/owner/repo/issues/2",
                        "labels": [],
                    },
                ],
            )
        return httpx.Response(503)

    collector = GitHubCollector(transport=httpx.MockTransport(handler), sleep=lambda _: None)
    config = github_config(max_retries=0)
    outcome = collect_sources(db, config, now, collectors=[collector])

    assert outcome.source_status["github"]["ok"] is False
    assert "HTTP 503" in "\n".join(outcome.source_status["github"]["errors"])
    assert db.get_checkpoints("github")["owner/repo"]["since"] == "2026-01-10T00:00:00Z"


def test_github_collector_retries_rate_limit_and_hides_token(
    db: Database, now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = "ghp_" + "c" * 36
    monkeypatch.setenv("GITHUB_TOKEN", token)
    attempts = {"issues": 0}
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/owner/repo":
            return httpx.Response(200, json={"full_name": "owner/repo", "updated_at": "2026-01-01T00:00:00Z"})
        attempts["issues"] += 1
        if attempts["issues"] == 1:
            return httpx.Response(429, headers={"retry-after": "0"})
        return httpx.Response(200, json=[])

    collector = GitHubCollector(
        transport=httpx.MockTransport(handler),
        sleep=sleeps.append,
    )
    config = github_config(max_retries=2)
    outcome = collect_sources(db, config, now, collectors=[collector])

    assert outcome.source_status["github"]["ok"] is True
    assert attempts["issues"] == 2
    assert sleeps == [0.0]
    assert token not in json.dumps(outcome.source_status, ensure_ascii=False)
