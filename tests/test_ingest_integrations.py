"""Issue #12: local export adapters for Notion, Google Drive, and ai-context-sync."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from agent_radar.config import AppConfig
from agent_radar.service import collect_sources
from agent_radar.storage import Database


def _write_export_tree(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    notion = tmp_path / "notion_export"
    (notion / "Team").mkdir(parents=True)
    (notion / "Team" / "Page.md").write_text(
        "# 会議メモ\n毎回の議事録づくりを自動化したい。担当 alice@example.com\n",
        encoding="utf-8",
    )

    drive = tmp_path / "drive_export"
    drive.mkdir()
    (drive / "Plan.md").write_text("# 計画\n手作業の棚卸しを減らす手順をまとめる。\n", encoding="utf-8")

    ai_context = tmp_path / "ai_context"
    (ai_context / "conversations" / "dsh").mkdir(parents=True)
    (ai_context / "conversations" / "dsh" / "2026-01-15-note.md").write_text(
        "# 決定\n定期確認の手作業を自動化する方針にした。\n", encoding="utf-8"
    )

    sensitive = tmp_path / "sensitive_export"
    sensitive.mkdir()
    (sensitive / "secret.md").write_text(
        "# 秘密\nこの内容は既定では取り込まない SECRET-VALUE\n", encoding="utf-8"
    )
    return notion, drive, ai_context, sensitive


def _config(notion: Path, drive: Path, ai_context: Path, sensitive: Path) -> AppConfig:
    return AppConfig.model_validate(
        {
            "general": {"timezone": "UTC"},
            "privacy": {"allow_sensitive_sources": False},
            "collectors": {
                "local": {
                    "enabled": True,
                    "roots": [
                        {"path": str(notion), "sensitivity": "normal"},
                        {"path": str(drive), "sensitivity": "normal"},
                        {"path": str(ai_context), "sensitivity": "normal"},
                        {"path": str(sensitive), "sensitivity": "sensitive"},
                    ],
                },
                "github": {"enabled": False},
            },
        }
    )


def test_export_roots_are_idempotent_traceable_and_exclude_sensitive(tmp_path: Path) -> None:
    notion, drive, ai_context, sensitive = _write_export_tree(tmp_path)
    config = _config(notion, drive, ai_context, sensitive)
    now = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)

    database = Database(tmp_path / "agent-radar.db")
    try:
        first = collect_sources(database, config, now)
        assert first.source_status["local"]["ok"] is True
        assert any("sensitive local root" in warning for warning in first.source_status["local"]["warnings"])
        observations = database.list_observations(active_only=True)
        assert len(observations) >= 3
        assert any(str(notion.name) in item.source_id for item in observations)
        assert any(str(drive.name) in item.source_id for item in observations)
        assert any(str(ai_context.name) in item.source_id for item in observations)
        assert all("SECRET-VALUE" not in item.text_redacted for item in observations)
        assert all("alice@example.com" not in item.text_redacted for item in observations)
        assert all(item.metadata.get("locator") for item in observations)
        assert all(item.source_uri.startswith("local:") for item in observations)

        second = collect_sources(database, config, now)
        assert second.observation_count == 0
        assert len(database.list_observations(active_only=True)) == len(observations)

        page = notion / "Team" / "Page.md"
        page.write_text(
            "# 会議メモ\n毎回の議事録づくりを自動化したい。担当 alice@example.com\n"
            "# 追加\n新しい議題を記録する。\n",
            encoding="utf-8",
        )
        third = collect_sources(database, config, now)
        assert third.observation_count > 0
        updated = database.list_observations(active_only=True)
        assert any("新しい議題" in item.text_redacted for item in updated)
        assert sum(1 for item in updated if "毎回の議事録" in item.text_redacted) >= 1
    finally:
        database.close()
