"""Issue #4: redaction and source boundaries."""

from __future__ import annotations

from pathlib import Path

from agent_radar.config import PrivacyConfig
from agent_radar.privacy import is_secret_filename, is_within_root, redact_data, redact_text


def test_redact_text_masks_secrets_contacts_and_keeps_dates() -> None:
    token = "ghp_" + "a" * 36
    text = f"mail alice@example.com token {token} api_key=abc123 phone 090-1234-5678 date 2026-01-15"
    redacted, counts = redact_text(text, PrivacyConfig())

    assert "alice@example.com" not in redacted
    assert token not in redacted
    assert "abc123" not in redacted
    assert "090-1234-5678" not in redacted
    assert "2026-01-15" in redacted
    assert counts["email"] == 1
    assert counts["github_token"] == 1
    assert counts["secret_assignment"] == 1
    assert counts["phone"] == 1


def test_redact_text_applies_extra_patterns() -> None:
    config = PrivacyConfig(extra_redaction_patterns=[r"project-[A-Z]+"])
    redacted, counts = redact_text("project-ALPHA and project-BETA", config)
    assert redacted == "[REDACTED] and [REDACTED]"
    assert counts["extra_0"] == 2


def test_redact_data_recurses_into_metadata() -> None:
    redacted, counts = redact_data(
        {"note": "alice@example.com", "items": ["ghp_" + "b" * 36, {"phone": "090-1234-5678"}]},
        PrivacyConfig(),
    )
    assert "alice@example.com" not in redacted["note"]
    assert "ghp_" not in redacted["items"][0]
    assert redacted["items"][1]["phone"] == "[REDACTED]"
    assert counts["email"] == 1
    assert counts["github_token"] == 1
    assert counts["phone"] == 1


def test_secret_filenames_and_root_boundaries(tmp_path: Path) -> None:
    assert is_secret_filename(".env") is True
    assert is_secret_filename("id_rsa.pub") is True
    assert is_secret_filename("secrets.yaml") is True
    assert is_secret_filename("notes.md") is False

    root = tmp_path / "notes"
    root.mkdir()
    assert is_within_root(root / "a.md", root) is True
    assert is_within_root(root / ".." / "outside.md", root) is False
    assert is_within_root(tmp_path / "elsewhere" / "a.md", root) is False
