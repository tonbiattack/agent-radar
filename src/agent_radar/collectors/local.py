"""Local allowlisted Markdown / JSONL collector."""

from __future__ import annotations

import fnmatch
import json
import os
import re
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any

from ..config import AppConfig
from ..models import Observation
from ..privacy import is_secret_filename, is_within_root, redact_data, redact_text
from ..util import parse_iso, sha256_bytes, sha256_text, stable_id, truncate_text
from .base import CollectionBatch, CollectionChunk, Collector

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_SKIP_DIRS = {"node_modules", "__pycache__", ".venv", ".git", ".hg", ".svn"}
_GENERATED_DIRS = {"logs", "outputs"}
_AI_CONTEXT_FILES = {"AGENTS.md", "state.json"}
_FRONT_MATTER_KEYS = (
    "title",
    "source",
    "doc_id",
    "drive_modified",
    "synced_at",
    "created",
    "format",
    "kind",
    "conflict_of",
    "generated_by",
    "tags",
    "aliases",
)


class LocalCollector(Collector):
    source_type = "local"

    def collect(
        self,
        cursors: dict[str, dict[str, Any]],
        config: AppConfig,
        now: datetime,
    ) -> CollectionBatch:
        local = config.collectors.local
        privacy = config.privacy
        batch = CollectionBatch(source_type=self.source_type)
        if not local.enabled:
            return batch

        for root_cfg in local.roots:
            root = Path(root_cfg.path)
            root_key = str(root)
            root_label = f"{root.name or 'root'}-{sha256_text(root_key)[:6]}"
            if root_cfg.sensitivity == "sensitive" and not privacy.allow_sensitive_sources:
                batch.warnings.append(
                    f"skipped sensitive local root (disabled by privacy.allow_sensitive_sources): {root}"
                )
                continue
            if root.is_symlink():
                batch.warnings.append(f"skipped symlink local root: {root}")
                continue
            if not root.exists() or not root.is_dir():
                batch.warnings.append(f"local root is not a readable directory: {root}")
                continue

            previous = cursors.get(root_key) or {}
            previous_files: dict[str, dict[str, Any]] = (
                previous.get("files", {}) if isinstance(previous, dict) else {}
            )
            current_files: dict[str, dict[str, Any]] = dict(previous_files)
            seen_files: set[str] = set()
            emitted_any = False
            is_ai_context = local.skip_generated_files and _is_ai_context_root(root)

            for rel_path in self._iter_files(
                root,
                local.extensions,
                local.exclude_globs,
                batch,
                skip_generated_dirs=is_ai_context,
            ):
                if is_ai_context and rel_path in _AI_CONTEXT_FILES:
                    continue
                seen_files.add(rel_path)
                path = root / rel_path
                try:
                    if path.is_symlink() or not is_within_root(path, root):
                        batch.warnings.append(f"skipped path outside root or symlink: {rel_path}")
                        continue
                    size = path.stat().st_size
                    if size > local.max_file_bytes:
                        batch.warnings.append(f"skipped oversized file: {rel_path}")
                        continue
                    raw = path.read_bytes()
                except OSError as exc:
                    batch.warnings.append(f"failed to read {rel_path}: {type(exc).__name__}")
                    continue

                raw_hash = sha256_bytes(raw)
                prior = previous_files.get(rel_path) or {}
                if prior.get("hash") == raw_hash:
                    continue

                if b"\x00" in raw:
                    batch.warnings.append(f"skipped binary file: {rel_path}")
                    continue
                try:
                    text = raw.decode("utf-8-sig")
                except UnicodeDecodeError:
                    batch.warnings.append(f"skipped non-UTF-8 file: {rel_path}")
                    continue

                if rel_path.lower().endswith(".jsonl"):
                    observations, warnings = self._parse_jsonl(
                        text, rel_path, root_label, root_key, now, config, root_cfg.sensitivity
                    )
                else:
                    observations, warnings = self._parse_markdown(
                        text,
                        rel_path,
                        root_label,
                        root_key,
                        now,
                        config,
                        local.max_observation_chars,
                        root_cfg.sensitivity,
                    )
                batch.warnings.extend(warnings)

                observation_ids = [obs.id for obs in observations]
                old_ids = [str(item) for item in prior.get("observation_ids", [])]
                deactivate = [old_id for old_id in old_ids if old_id not in set(observation_ids)]
                current_files[rel_path] = {"hash": raw_hash, "observation_ids": observation_ids}
                if observations or deactivate:
                    emitted_any = True
                    batch.chunks.append(
                        CollectionChunk(
                            observations=observations,
                            deactivate_ids=deactivate,
                            cursor_key=root_key,
                            cursor={"files": current_files},
                        )
                    )

            for old_path in sorted(set(previous_files) - seen_files):
                old_ids = [str(item) for item in previous_files[old_path].get("observation_ids", [])]
                current_files.pop(old_path, None)
                if old_ids:
                    emitted_any = True
                    batch.chunks.append(
                        CollectionChunk(
                            deactivate_ids=old_ids,
                            cursor_key=root_key,
                            cursor={"files": current_files},
                        )
                    )
            if not emitted_any:
                # Persist the cursor even when nothing changed.
                batch.chunks.append(CollectionChunk(cursor_key=root_key, cursor={"files": current_files}))
        return batch

    def _iter_files(
        self,
        root: Path,
        extensions: list[str],
        exclude_globs: list[str],
        batch: CollectionBatch,
        *,
        skip_generated_dirs: bool = False,
    ) -> list[str]:
        found: list[str] = []
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            kept_dirs = []
            for name in dirnames:
                if name.startswith(".") or name in _SKIP_DIRS:
                    continue
                if skip_generated_dirs and name in _GENERATED_DIRS:
                    continue
                candidate = Path(dirpath) / name
                if candidate.is_symlink():
                    batch.warnings.append(
                        f"skipped symlink directory: {candidate.relative_to(root).as_posix()}"
                    )
                    continue
                kept_dirs.append(name)
            dirnames[:] = sorted(kept_dirs)
            for name in sorted(filenames):
                if name.startswith(".") or is_secret_filename(name):
                    continue
                path = Path(dirpath) / name
                if path.is_symlink():
                    batch.warnings.append(f"skipped symlink file: {path.relative_to(root).as_posix()}")
                    continue
                if path.suffix.lower() not in extensions:
                    continue
                rel = path.relative_to(root).as_posix()
                if any(fnmatch.fnmatch(rel, pattern) for pattern in exclude_globs):
                    continue
                found.append(rel)
        return found

    def _make_observation(
        self,
        *,
        rel_path: str,
        source_id: str,
        text: str,
        occurred_at: datetime | None,
        now: datetime,
        config: AppConfig,
        metadata: dict[str, Any],
        sensitivity: str,
    ) -> tuple[Observation | None, dict[str, int]]:
        redacted_text, counts = redact_text(text.strip(), config.privacy)
        if not redacted_text.strip():
            return None, counts
        redacted_meta, meta_counts = redact_data(metadata, config.privacy)
        for key, value in meta_counts.items():
            counts[key] = counts.get(key, 0) + value
        obs_id = stable_id("obs", self.source_type, source_id)
        return (
            Observation(
                id=obs_id,
                source_type=self.source_type,
                source_id=source_id,
                source_uri=redacted_meta.get("source_uri") or f"local:{rel_path}",
                occurred_at=occurred_at,
                collected_at=now,
                content_hash=sha256_text(redacted_text),
                text_redacted=redacted_text,
                metadata=redacted_meta,
                sensitivity="sensitive" if sensitivity == "sensitive" else "normal",
                active=True,
            ),
            counts,
        )

    def _parse_markdown(
        self,
        text: str,
        rel_path: str,
        root_label: str,
        root_key: str,
        now: datetime,
        config: AppConfig,
        max_chars: int,
        sensitivity: str,
    ) -> tuple[list[Observation], list[str]]:
        front_matter, body, line_offset = _parse_front_matter(text)
        if config.collectors.local.skip_generated_files and _is_generated_agent_radar(body, front_matter):
            return [], []
        context_metadata, context_uri, occurred_at = _context_metadata(front_matter, rel_path)
        observations: list[Observation] = []
        sections: list[tuple[str, list[tuple[int, str]]]] = []
        heading_stack: list[tuple[int, str]] = []
        current_lines: list[tuple[int, str]] = []
        current_title = "intro"

        def flush() -> None:
            nonlocal current_lines
            if current_lines and any(line.strip() for _, line in current_lines):
                sections.append((current_title, current_lines))
            current_lines = []

        for index, line in enumerate(body.splitlines(), start=line_offset + 1):
            match = _HEADING_RE.match(line)
            if match:
                flush()
                level = len(match.group(1))
                heading_text = match.group(2).strip()
                heading_stack = [(lvl, title) for lvl, title in heading_stack if lvl < level]
                heading_stack.append((level, heading_text))
                current_title = " / ".join(title for _, title in heading_stack)
                current_lines = [(index, line)]
            else:
                current_lines.append((index, line))
        flush()

        used_anchors: dict[str, int] = {}
        for section_title, section_lines in sections:
            redacted_title, _ = redact_text(section_title, config.privacy)
            anchor = _slugify(redacted_title)
            used_anchors[anchor] = used_anchors.get(anchor, 0) + 1
            if used_anchors[anchor] > 1:
                anchor = f"{anchor}-{used_anchors[anchor]}"
            pieces = _split_lines(section_lines, max_chars)
            for part_index, (piece_text, piece_start, piece_end) in enumerate(pieces, start=1):
                if not piece_text.strip():
                    continue
                source_suffix = anchor if len(pieces) == 1 else f"{anchor}:part{part_index}"
                source_id = f"{root_label}/{rel_path}#{source_suffix}"
                locator = f"local:{root_label}/{rel_path}#L{piece_start}-L{piece_end}"
                metadata = {
                    **context_metadata,
                    "root": root_key,
                    "path": rel_path,
                    "line_start": piece_start,
                    "line_end": piece_end,
                    "section": section_title,
                    "locator": locator,
                    "format": "markdown",
                    "source_uri": context_uri or f"local:{root_label}/{rel_path}",
                }
                observation, _counts = self._make_observation(
                    rel_path=rel_path,
                    source_id=source_id,
                    text=piece_text,
                    occurred_at=occurred_at,
                    now=now,
                    config=config,
                    metadata=metadata,
                    sensitivity=sensitivity,
                )
                if observation:
                    observations.append(observation)
        return observations, []

    def _parse_jsonl(
        self,
        text: str,
        rel_path: str,
        root_label: str,
        root_key: str,
        now: datetime,
        config: AppConfig,
        sensitivity: str,
    ) -> tuple[list[Observation], list[str]]:
        observations: list[Observation] = []
        warnings: list[str] = []
        seen_ids: set[str] = set()
        for line_number, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                warnings.append(f"invalid JSONL at {rel_path}:L{line_number}: {exc.msg}")
                continue
            if not isinstance(record, dict):
                warnings.append(f"JSONL record is not an object at {rel_path}:L{line_number}")
                continue
            record_id = record.get("source_id")
            text_value = record.get("text")
            if not isinstance(record_id, str) or not record_id.strip() or not isinstance(text_value, str):
                warnings.append(f"JSONL record needs string source_id and text at {rel_path}:L{line_number}")
                continue
            redacted_record_id, _ = redact_text(record_id.strip(), config.privacy)
            if not redacted_record_id.strip():
                redacted_record_id = f"line-{line_number}"
            if len(text_value) > config.collectors.local.max_observation_chars:
                text_value = truncate_text(text_value, config.collectors.local.max_observation_chars)
            occurred_at = None
            raw_occurred = record.get("occurred_at")
            if raw_occurred is not None:
                if isinstance(raw_occurred, str):
                    try:
                        occurred_at = parse_iso(raw_occurred)
                    except ValueError:
                        warnings.append(f"invalid occurred_at at {rel_path}:L{line_number}")
                else:
                    warnings.append(f"invalid occurred_at at {rel_path}:L{line_number}")
            source_id = f"{root_label}/{rel_path}#{redacted_record_id}"
            if source_id in seen_ids:
                warnings.append(
                    f"duplicate JSONL source_id {redacted_record_id!r} at {rel_path}:L{line_number}"
                )
                continue
            seen_ids.add(source_id)
            metadata: dict[str, Any] = {
                "root": root_key,
                "path": rel_path,
                "line": line_number,
                "locator": f"local:{root_label}/{rel_path}#L{line_number}",
                "format": "jsonl",
                "source_uri": f"local:{root_label}/{rel_path}",
            }
            for key in ("source_uri", "tags", "repo", "title", "kind", "labels", "url"):
                if key in record and record[key] is not None:
                    metadata[key] = record[key]
            observation, _counts = self._make_observation(
                rel_path=rel_path,
                source_id=source_id,
                text=text_value,
                occurred_at=occurred_at,
                now=now,
                config=config,
                metadata=metadata,
                sensitivity=sensitivity,
            )
            if observation:
                observations.append(observation)
        return observations, warnings


def _slugify(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).lower().strip()
    slug = re.sub(r"[^\w\u3040-\u30ff\u3400-\u9fff]+", "-", normalized, flags=re.UNICODE)
    slug = re.sub(r"-+", "-", slug).strip("-")
    return slug or "section"


def _is_ai_context_root(root: Path) -> bool:
    # state.json is kept by ai-context-sync's own state directory, not necessarily
    # next to the synced Markdown files. AGENTS.md and conversations/ identify the root.
    return (root / "AGENTS.md").is_file() and (root / "conversations").is_dir()


def _parse_front_matter(text: str) -> tuple[dict[str, str], str, int]:
    """Parse a simple leading YAML-style front matter block, preserving line offsets."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text, 0
    for index in range(1, len(lines)):
        if lines[index].strip() not in {"---", "..."}:
            continue
        metadata: dict[str, str] = {}
        for line in lines[1:index]:
            if ":" not in line:
                continue
            key, value = line.split(":", 1)
            key = key.strip()
            if key:
                metadata[key] = value.strip().strip('"').strip("'")
        return metadata, "\n".join(lines[index + 1 :]), index + 1
    return {}, text, 0


def _context_metadata(
    front_matter: dict[str, str], rel_path: str = ""
) -> tuple[dict[str, Any], str | None, datetime | None]:
    if not front_matter:
        return {}, None, None
    metadata = {key: front_matter[key] for key in _FRONT_MATTER_KEYS if front_matter.get(key)}
    if metadata.get("format"):
        metadata["source_format"] = metadata.pop("format")
    source = front_matter.get("source")
    doc_id = front_matter.get("doc_id")
    source_uri = None
    if source or doc_id:
        source_uri = f"ai-context:{source or 'unknown'}/{doc_id or rel_path or 'unknown'}"
    occurred_at = None
    for key in ("created", "drive_modified", "synced_at"):
        raw = front_matter.get(key)
        if raw:
            try:
                occurred_at = parse_iso(raw)
            except ValueError:
                occurred_at = None
            if occurred_at is not None:
                break
    return metadata, source_uri, occurred_at


def _is_generated_agent_radar(body: str, front_matter: dict[str, str]) -> bool:
    if front_matter.get("generated_by") == "agent-radar":
        return True
    stripped = body.lstrip()
    return stripped.startswith("# agent-radar digest (") or stripped.startswith("# Handoff: ")


def _split_lines(lines: list[tuple[int, str]], max_chars: int) -> list[tuple[str, int, int]]:
    """Split numbered lines into pieces of at most max_chars characters."""
    if not lines:
        return []
    full_text = "\n".join(line for _, line in lines)
    if len(full_text) <= max_chars:
        return [(full_text, lines[0][0], lines[-1][0])]
    pieces: list[tuple[str, int, int]] = []
    current: list[str] = []
    current_start = lines[0][0]
    current_line_end = lines[0][0]
    current_len = 0
    for line_no, line in lines:
        if len(line) > max_chars:
            if current:
                pieces.append(("\n".join(current), current_start, current_line_end))
                current = []
                current_len = 0
            for offset in range(0, len(line), max_chars):
                pieces.append((line[offset : offset + max_chars], line_no, line_no))
            continue
        projected = current_len + len(line) + (1 if current else 0)
        if current and projected > max_chars:
            pieces.append(("\n".join(current), current_start, current_line_end))
            current = []
            current_len = 0
        if not current:
            current_start = line_no
        current.append(line)
        current_len = projected
        current_line_end = line_no
    if current:
        pieces.append(("\n".join(current), current_start, current_line_end))
    return pieces
