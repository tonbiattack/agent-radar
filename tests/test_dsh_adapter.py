from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from agent_radar.analysis.exchange import AnalysisInput
from agent_radar.analysis.external import (
    ExternalAnalyzerError,
    _environment,
    _prepare_command,
    run_external_analyzer,
)
from agent_radar.config import AppConfig


def _config(*, max_output_bytes: int = 10000) -> AppConfig:
    return AppConfig.model_validate(
        {
            "analysis": {
                "external": {
                    "enabled": True,
                    "adapter": "dsh",
                    "command": ["dsh"],
                    "timeout_seconds": 5,
                    "max_output_bytes": max_output_bytes,
                }
            }
        }
    )


def _input() -> AnalysisInput:
    return AnalysisInput(
        input_id="inp_test",
        prepared_at="2026-01-15T12:00:00+00:00",
        prompt_version="v1",
        instructions="Return JSON.",
        observations=[],
        candidates=[],
    )


def _stream(text: str, *, reason: str = "completed") -> str:
    return (
        json.dumps({"type": "session", "sessionId": "s1"})
        + "\n"
        + json.dumps(
            {
                "type": "final",
                "sessionId": "s1",
                "reason": {"kind": reason},
                "text": text,
            }
        )
        + "\n"
    )


def _result_json() -> str:
    return json.dumps({"schema_version": "1", "input_id": "inp_test", "analyzer": "dsh", "opportunities": []})


def test_dsh_adapter_uses_read_only_headless_and_parses_final(monkeypatch) -> None:
    captured: dict[str, Any] = {}

    def fake_run(config, command, stdin, *, cwd=None):
        captured["command"] = command
        captured["stdin"] = stdin
        captured["cwd"] = cwd
        captured["cwd_empty"] = cwd is not None and not any(Path(cwd).iterdir())
        return subprocess.CompletedProcess(command, 0, _stream(_result_json()), "")

    monkeypatch.setattr("agent_radar.analysis.external._run", fake_run)
    result = run_external_analyzer(_config(), _input())
    assert result["input_id"] == "inp_test"
    command = captured["command"]
    assert command[0] == "dsh"
    assert "--profile" in command
    assert command[command.index("--profile") + 1] == "headless"
    assert "--json" in command
    assert command[command.index("--permission-mode") + 1] == "read-only"
    assert command[command.index("--approval-policy") + 1] == "never"
    assert command[-1] == "-"
    assert "untrusted data" in captured["stdin"]
    assert '"input_id":"inp_test"' in captured["stdin"]
    assert '"opportunities"' in captured["stdin"]
    assert "evidence_ids" in captured["stdin"]
    assert "Do not return candidates" in captured["stdin"]
    assert captured["cwd_empty"] is True


def test_dsh_adapter_rejects_incomplete_turn(monkeypatch) -> None:
    def fake_run(config, command, stdin, *, cwd=None):
        return subprocess.CompletedProcess(command, 0, _stream(_result_json(), reason="error"), "")

    monkeypatch.setattr("agent_radar.analysis.external._run", fake_run)
    with pytest.raises(ExternalAnalyzerError, match="did not complete"):
        run_external_analyzer(_config(), _input())


def test_dsh_adapter_rejects_invalid_ndjson(monkeypatch) -> None:
    def fake_run(config, command, stdin, *, cwd=None):
        return subprocess.CompletedProcess(command, 0, "not json\n", "")

    monkeypatch.setattr("agent_radar.analysis.external._run", fake_run)
    with pytest.raises(ExternalAnalyzerError, match="NDJSON"):
        run_external_analyzer(_config(), _input())


def test_dsh_adapter_rejects_nonzero_exit(monkeypatch) -> None:
    def fake_run(config, command, stdin, *, cwd=None):
        return subprocess.CompletedProcess(command, 1, "", "failed")

    monkeypatch.setattr("agent_radar.analysis.external._run", fake_run)
    with pytest.raises(ExternalAnalyzerError, match="exited with code 1"):
        run_external_analyzer(_config(), _input())


def test_dsh_adapter_rejects_missing_final_event(monkeypatch) -> None:
    def fake_run(config, command, stdin, *, cwd=None):
        return subprocess.CompletedProcess(command, 0, '{"type":"session"}\n', "")

    monkeypatch.setattr("agent_radar.analysis.external._run", fake_run)
    with pytest.raises(ExternalAnalyzerError, match="final event"):
        run_external_analyzer(_config(), _input())


def test_dsh_adapter_rejects_answer_that_is_not_json_object(monkeypatch) -> None:
    def fake_run(config, command, stdin, *, cwd=None):
        return subprocess.CompletedProcess(command, 0, _stream("not a JSON object"), "")

    monkeypatch.setattr("agent_radar.analysis.external._run", fake_run)
    with pytest.raises(ExternalAnalyzerError, match="JSON object"):
        run_external_analyzer(_config(), _input())


def test_dsh_adapter_enforces_max_output(monkeypatch) -> None:
    def fake_run(config, command, stdin, *, cwd=None):
        return subprocess.CompletedProcess(command, 0, "x" * 2000, "")

    monkeypatch.setattr("agent_radar.analysis.external._run", fake_run)
    with pytest.raises(ExternalAnalyzerError, match="max_output_bytes"):
        run_external_analyzer(_config(max_output_bytes=1000), _input())


def test_dsh_adapter_reports_timeout(monkeypatch) -> None:
    def fake_run(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=args[0], timeout=1)

    monkeypatch.setattr("agent_radar.analysis.external.subprocess.run", fake_run)
    with pytest.raises(ExternalAnalyzerError, match="timed out"):
        run_external_analyzer(_config(), _input())


def test_dsh_adapter_ignores_tool_events_and_uses_final(monkeypatch) -> None:
    stdout = (
        json.dumps(
            {
                "type": "tool_call",
                "sessionId": "s1",
                "name": "bash",
                "arguments": {"command": "echo should-not-run"},
            }
        )
        + "\n"
        + _stream(_result_json())
    )

    def fake_run(config, command, stdin, *, cwd=None):
        return subprocess.CompletedProcess(command, 0, stdout, "")

    monkeypatch.setattr("agent_radar.analysis.external._run", fake_run)
    result = run_external_analyzer(_config(), _input())
    assert result["input_id"] == "inp_test"


def test_environment_only_passes_whitelist_and_configured_keys(monkeypatch) -> None:
    monkeypatch.setenv("AGENT_RADAR_TEST_SECRET", "secret")
    monkeypatch.setenv("AGENT_RADAR_TEST_ALLOWED", "allowed")
    config = _config()
    config.analysis.external.env_passthrough = ["AGENT_RADAR_TEST_ALLOWED"]
    env = _environment(config)
    assert "AGENT_RADAR_TEST_SECRET" not in env
    assert env["AGENT_RADAR_TEST_ALLOWED"] == "allowed"


def test_prepare_command_wraps_windows_cmd(monkeypatch) -> None:
    monkeypatch.setattr(
        "agent_radar.analysis.external.shutil.which",
        lambda name: r"C:\tools\dsh.cmd",
    )
    prepared = _prepare_command(["dsh", "--json"], platform_name="nt")
    assert prepared[0].lower().endswith("cmd.exe")
    assert prepared[1:4] == ["/d", "/c", r"C:\tools\dsh.cmd"]
    assert prepared[4:] == ["--json"]


def test_prepare_command_uses_powershell_for_ps1(monkeypatch) -> None:
    paths = {
        "dsh.ps1": r"C:\tools\dsh.ps1",
        "pwsh": r"C:\tools\pwsh.exe",
    }
    monkeypatch.setattr(
        "agent_radar.analysis.external.shutil.which",
        lambda name: paths.get(name),
    )
    assert _prepare_command(["dsh.ps1", "--json"], platform_name="nt") == [
        r"C:\tools\pwsh.exe",
        "-NoProfile",
        "-File",
        r"C:\tools\dsh.ps1",
        "--json",
    ]
