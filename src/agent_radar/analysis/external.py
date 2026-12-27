"""Explicit-consent external analyzer runner (argument-based, no shell)."""

from __future__ import annotations

import json
import os
import subprocess
from typing import Any

from ..config import AppConfig
from ..privacy import redact_text
from .exchange import AnalysisInput


class ExternalAnalyzerError(Exception):
    pass


def format_external_preview(config: AppConfig, analysis_input: AnalysisInput) -> str:
    external = config.analysis.external
    payload = analysis_input.model_dump_json()
    sources = sorted({item.source_type for item in analysis_input.observations})
    command_parts = [redact_text(part, config.privacy)[0] for part in external.command] or [
        "(not configured)"
    ]
    preview_limit = 500
    payload_preview = redact_text(payload[:preview_limit], config.privacy)[0]
    suffix = "..." if len(payload) > preview_limit else ""
    return (
        "External analyzer preview:\n"
        f"  destination: {' '.join(command_parts)}\n"
        f"  observations: {len(analysis_input.observations)}\n"
        f"  candidates: {len(analysis_input.candidates)}\n"
        f"  sources: {', '.join(sources) if sources else '(none)'}\n"
        f"  payload chars: {len(payload)} / {config.privacy.max_external_chars}\n"
        "  content preview:\n"
        f"{payload_preview}{suffix}\n"
        "No content has been sent yet."
    )


def run_external_analyzer(config: AppConfig, analysis_input: AnalysisInput) -> dict[str, Any]:
    external = config.analysis.external
    if not external.enabled:
        raise ExternalAnalyzerError(
            "external analyzer is disabled; set analysis.external.enabled = true explicitly"
        )
    if not external.command:
        raise ExternalAnalyzerError("analysis.external.command is empty")
    payload = analysis_input.model_dump_json()
    if len(payload) > config.privacy.max_external_chars:
        raise ExternalAnalyzerError(
            "payload exceeds privacy.max_external_chars "
            f"({len(payload)} > {config.privacy.max_external_chars})"
        )
    env_keys = (
        "PATH",
        "SYSTEMROOT",
        "TEMP",
        "TMP",
        "HOME",
        "USERPROFILE",
        "LANG",
        "LC_ALL",
    )
    env = {key: os.environ[key] for key in env_keys if key in os.environ}
    for key in external.env_passthrough:
        if key in os.environ:
            env[key] = os.environ[key]
    try:
        completed = subprocess.run(
            external.command,
            input=payload,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=external.timeout_seconds,
            env=env,
            shell=False,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ExternalAnalyzerError("external analyzer timed out") from exc
    except OSError as exc:
        raise ExternalAnalyzerError(f"external analyzer could not be started: {type(exc).__name__}") from exc
    if completed.returncode != 0:
        raise ExternalAnalyzerError(f"external analyzer exited with code {completed.returncode}")
    if len(completed.stdout.encode("utf-8")) > external.max_output_bytes:
        raise ExternalAnalyzerError("external analyzer output exceeded max_output_bytes")
    try:
        data = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise ExternalAnalyzerError("external analyzer output is not valid JSON") from exc
    if not isinstance(data, dict):
        raise ExternalAnalyzerError("external analyzer output must be a JSON object")
    return data
