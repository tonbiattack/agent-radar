from __future__ import annotations

import base64
from datetime import datetime

import httpx
import pytest

from agent_radar.config import AppConfig
from agent_radar.oss import OSSDiscoveryError, run_oss_search, search_oss


def _config() -> AppConfig:
    return AppConfig.model_validate(
        {
            "general": {"timezone": "UTC"},
            "collectors": {
                "local": {"enabled": False},
                "github": {"enabled": False},
                "oss": {
                    "limit": 2,
                    "retry_base_seconds": 0,
                    "retry_max_seconds": 10,
                },
            },
        }
    )


def _repo(name: str = "acme/tool", *, description: str = "A PDF tool") -> dict:
    return {
        "full_name": name,
        "html_url": f"https://github.com/{name}",
        "description": description,
        "language": "Python",
        "license": {"spdx_id": "MIT"},
        "stargazers_count": 42,
        "forks_count": 3,
        "open_issues_count": 4,
        "pushed_at": "2026-01-10T00:00:00Z",
        "updated_at": "2026-01-11T00:00:00Z",
        "archived": False,
        "topics": ["pdf"],
    }


def _handler(
    requests: list[tuple[str, str, dict[str, str]]],
    *,
    items: list[dict] | None = None,
):
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, request.url.path, dict(request.url.params)))
        if request.url.path == "/search/repositories":
            return httpx.Response(200, json={"items": items if items is not None else [_repo()]})
        if request.url.path.endswith("/readme"):
            content = base64.b64encode(b"# Tool\nRead me.").decode()
            return httpx.Response(200, json={"content": content, "encoding": "base64"})
        if request.url.path.endswith("/issues"):
            return httpx.Response(
                200,
                json=[{"title": "Bug report"}, {"title": "PR", "pull_request": {"url": "x"}}],
            )
        return httpx.Response(404, json={})

    return handler


def test_search_oss_verifies_readme_and_issues_with_get_only() -> None:
    requests: list[tuple[str, str, dict[str, str]]] = []
    candidates = search_oss(
        _config(),
        "pdf tool",
        transport=httpx.MockTransport(_handler(requests)),
        sleep=lambda _: None,
        clock=lambda: 1000,
    )
    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate["full_name"] == "acme/tool"
    assert candidate["readme_present"] is True
    assert candidate["readme_excerpt"] == "# Tool\nRead me."
    assert candidate["open_issue_titles"] == ["Bug report"]
    assert {method for method, _, _ in requests} == {"GET"}
    assert {path for _, path, _ in requests} == {
        "/search/repositories",
        "/repos/acme/tool/readme",
        "/repos/acme/tool/issues",
    }


def test_search_oss_retries_rate_limit() -> None:
    calls = {"search": 0}
    requests: list[tuple[str, str, dict[str, str]]] = []
    base_handler = _handler(requests)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/search/repositories":
            calls["search"] += 1
            if calls["search"] == 1:
                return httpx.Response(
                    403,
                    headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1005"},
                    json={"message": "rate limit"},
                )
        return base_handler(request)

    sleeps: list[float] = []
    candidates = search_oss(
        _config(),
        "pdf tool",
        transport=httpx.MockTransport(handler),
        sleep=sleeps.append,
        clock=lambda: 1000,
    )
    assert len(candidates) == 1
    assert sleeps[0] == 5.0
    assert calls["search"] == 2


def test_search_oss_rejects_invalid_json() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not-json")

    with pytest.raises(OSSDiscoveryError):
        search_oss(_config(), "pdf", transport=httpx.MockTransport(handler), sleep=lambda _: None)


def test_search_oss_raises_on_missing_token_permission() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"message": "forbidden"})

    with pytest.raises(OSSDiscoveryError):
        search_oss(_config(), "pdf", transport=httpx.MockTransport(handler), sleep=lambda _: None)


def test_search_oss_records_404_verification_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/search/repositories":
            return httpx.Response(200, json={"items": [_repo()]})
        return httpx.Response(404, json={})

    candidates = search_oss(
        _config(),
        "pdf tool",
        transport=httpx.MockTransport(handler),
        sleep=lambda _: None,
    )
    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate["readme_present"] is False
    assert candidate["open_issue_titles"] is None
    assert any("404" in error for error in candidate["verification_errors"])


def test_search_oss_retries_server_error() -> None:
    calls = {"search": 0}
    requests: list[tuple[str, str, dict[str, str]]] = []
    base_handler = _handler(requests)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/search/repositories":
            calls["search"] += 1
            if calls["search"] == 1:
                return httpx.Response(500, json={"message": "server error"})
        return base_handler(request)

    candidate_list = search_oss(
        _config(),
        "pdf tool",
        transport=httpx.MockTransport(handler),
        sleep=lambda _: None,
    )
    assert len(candidate_list) == 1
    assert calls["search"] == 2


def test_search_oss_validates_query_and_limit() -> None:
    with pytest.raises(ValueError):
        search_oss(_config(), "   ")
    with pytest.raises(ValueError):
        search_oss(_config(), "pdf", limit=11)


def test_run_oss_search_creates_grounded_opportunity(db, now: datetime) -> None:
    requests: list[tuple[str, str, dict[str, str]]] = []
    outcome = run_oss_search(
        db,
        _config(),
        "pdf tool",
        now,
        transport=httpx.MockTransport(_handler(requests)),
        sleep=lambda _: None,
        clock=lambda: 1000,
    )
    assert outcome.stats.created == 1
    assert outcome.opportunity_id
    opportunity = db.get_opportunity(outcome.opportunity_id)
    assert opportunity is not None
    assert opportunity.category.value == "oss_discovery"
    assert "acme/tool" in opportunity.proposal
    assert "No external issue or PR was created." in opportunity.proposal
    assert opportunity.evidence[0].observation_id == outcome.observations[0].id
    observation = db.get_observation(outcome.observations[0].id)
    assert observation is not None
    assert observation.metadata["provider"] == "github_search"
    assert "github.com/acme/tool" in observation.text_redacted
    assert {method for method, _, _ in requests} == {"GET"}


def test_run_oss_search_empty_results_creates_nothing(db, now: datetime) -> None:
    requests: list[tuple[str, str, dict[str, str]]] = []
    outcome = run_oss_search(
        db,
        _config(),
        "no such repo",
        now,
        transport=httpx.MockTransport(_handler(requests, items=[])),
        sleep=lambda _: None,
    )
    assert outcome.candidates == []
    assert outcome.stats.created == 0
    assert db.count("opportunities") == 0
    assert db.count("observations") == 0


def test_oss_observations_redact_secret_text(db, now: datetime) -> None:
    secret = "ghp_" + "a" * 30
    requests: list[tuple[str, str, dict[str, str]]] = []
    outcome = run_oss_search(
        db,
        _config(),
        "pdf tool",
        now,
        transport=httpx.MockTransport(_handler(requests, items=[_repo(description=f"token {secret}")])),
        sleep=lambda _: None,
    )
    observation = db.get_observation(outcome.observations[0].id)
    assert observation is not None
    assert secret not in observation.text_redacted
    assert "[REDACTED]" in observation.text_redacted


def test_oss_report_and_proposal_redact_readme_and_issue_secrets(db, now: datetime) -> None:
    secret = "ghp_" + "b" * 30

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/search/repositories":
            return httpx.Response(200, json={"items": [_repo()]})
        if request.url.path.endswith("/readme"):
            content = base64.b64encode(f"# Tool\nContact {secret}".encode()).decode()
            return httpx.Response(200, json={"content": content, "encoding": "base64"})
        if request.url.path.endswith("/issues"):
            return httpx.Response(200, json=[{"title": f"Bug {secret}"}])
        return httpx.Response(404, json={})

    outcome = run_oss_search(
        db,
        _config(),
        "pdf tool",
        now,
        transport=httpx.MockTransport(handler),
        sleep=lambda _: None,
    )
    assert secret not in outcome.report
    assert secret not in outcome.candidates[0]["readme_excerpt"]
    assert outcome.opportunity_id is not None
    opportunity = db.get_opportunity(outcome.opportunity_id)
    assert opportunity is not None
    assert secret not in opportunity.proposal
    assert "[REDACTED]" in opportunity.proposal
