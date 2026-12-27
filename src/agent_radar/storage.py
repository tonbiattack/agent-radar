"""SQLite persistence with explicit schema migrations."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from .models import Evidence, Export, Feedback, Observation, Opportunity, ScanRun, Status
from .util import canonical_json, parse_iso, stable_id, to_iso

MIGRATIONS: list[tuple[int, str]] = [
    (
        1,
        """
        CREATE TABLE IF NOT EXISTS observations (
            id TEXT PRIMARY KEY,
            source_type TEXT NOT NULL,
            source_id TEXT NOT NULL,
            source_uri TEXT,
            occurred_at TEXT,
            collected_at TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            text_redacted TEXT NOT NULL,
            metadata TEXT NOT NULL DEFAULT '{}',
            sensitivity TEXT NOT NULL DEFAULT 'normal',
            active INTEGER NOT NULL DEFAULT 1,
            UNIQUE(source_type, source_id)
        );
        CREATE INDEX IF NOT EXISTS idx_observations_collected ON observations(collected_at);
        CREATE INDEX IF NOT EXISTS idx_observations_source ON observations(source_type, source_id);

        CREATE TABLE IF NOT EXISTS opportunities (
            id TEXT PRIMARY KEY,
            category TEXT NOT NULL,
            title TEXT NOT NULL,
            problem TEXT NOT NULL,
            proposal TEXT NOT NULL,
            rationale TEXT NOT NULL,
            next_action TEXT NOT NULL,
            confidence REAL NOT NULL,
            impact REAL NOT NULL,
            relevance REAL NOT NULL,
            effort REAL NOT NULL,
            novelty REAL NOT NULL,
            score REAL NOT NULL,
            fingerprint TEXT NOT NULL UNIQUE,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            notified_hash TEXT,
            snoozed_until TEXT,
            resolved_at TEXT,
            evidence_valid INTEGER NOT NULL DEFAULT 1
        );
        CREATE INDEX IF NOT EXISTS idx_opportunities_status ON opportunities(status);

        CREATE TABLE IF NOT EXISTS opportunity_evidence (
            opportunity_id TEXT NOT NULL,
            observation_id TEXT NOT NULL,
            locator TEXT NOT NULL,
            quote TEXT,
            content_hash TEXT NOT NULL,
            PRIMARY KEY (opportunity_id, observation_id, locator)
        );

        CREATE TABLE IF NOT EXISTS feedback (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            opportunity_id TEXT NOT NULL,
            decision TEXT NOT NULL,
            reason TEXT,
            snoozed_until TEXT,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_feedback_opportunity ON feedback(opportunity_id);

        CREATE TABLE IF NOT EXISTS scan_runs (
            id TEXT PRIMARY KEY,
            started_at TEXT NOT NULL,
            ended_at TEXT NOT NULL,
            source_status TEXT NOT NULL,
            observation_count INTEGER NOT NULL DEFAULT 0,
            analyzer_status TEXT NOT NULL,
            warning_count INTEGER NOT NULL DEFAULT 0,
            config_version TEXT NOT NULL,
            prompt_version TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS exports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT,
            created_at TEXT NOT NULL,
            opportunity_ids TEXT NOT NULL,
            delivery_channel TEXT NOT NULL,
            content_hash TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS checkpoints (
            source_type TEXT NOT NULL,
            source_key TEXT NOT NULL,
            cursor TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (source_type, source_key)
        );

        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """,
    ),
    (
        2,
        """
        CREATE TABLE IF NOT EXISTS hub_outbox (
            item_id TEXT PRIMARY KEY,
            created_at TEXT NOT NULL,
            opportunity_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            contract_version TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            path TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_hub_outbox_opportunity ON hub_outbox(opportunity_id);
        """,
    ),
]


class Database:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.migrate()

    def close(self) -> None:
        self.conn.close()

    def migrate(self) -> None:
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        applied = {
            row["version"] for row in self.conn.execute("SELECT version FROM schema_migrations").fetchall()
        }
        for version, sql in MIGRATIONS:
            if version in applied:
                continue
            with self.conn:
                self.conn.executescript(sql)
                self.conn.execute(
                    "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (version, to_iso(datetime.now().astimezone())),
                )

    def schema_version(self) -> int:
        row = self.conn.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()
        return int(row["v"] or 0)

    def count(self, table: str) -> int:
        if table not in {
            "observations",
            "opportunities",
            "opportunity_evidence",
            "feedback",
            "scan_runs",
            "exports",
            "checkpoints",
            "hub_outbox",
        }:
            raise ValueError(f"unknown table: {table}")
        row = self.conn.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()
        return int(row["c"])

    # ---- observations -------------------------------------------------
    def upsert_observation(self, observation: Observation) -> tuple[str, bool]:
        obs_id = stable_id("obs", observation.source_type, observation.source_id)
        existing = self.conn.execute(
            "SELECT * FROM observations WHERE source_type = ? AND source_id = ?",
            (observation.source_type, observation.source_id),
        ).fetchone()
        metadata_json = canonical_json(observation.metadata)
        occurred_iso = to_iso(observation.occurred_at)
        collected_iso = to_iso(observation.collected_at) or ""
        if existing is None:
            with self.conn:
                self.conn.execute(
                    """
                    INSERT INTO observations (
                        id, source_type, source_id, source_uri, occurred_at, collected_at,
                        content_hash, text_redacted, metadata, sensitivity, active
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        obs_id,
                        observation.source_type,
                        observation.source_id,
                        observation.source_uri,
                        occurred_iso,
                        collected_iso,
                        observation.content_hash,
                        observation.text_redacted,
                        metadata_json,
                        observation.sensitivity,
                        1 if observation.active else 0,
                    ),
                )
            return obs_id, True
        changed = (
            existing["content_hash"] != observation.content_hash
            or existing["text_redacted"] != observation.text_redacted
            or existing["source_uri"] != observation.source_uri
            or existing["occurred_at"] != occurred_iso
            or canonical_json(json.loads(existing["metadata"])) != metadata_json
            or existing["sensitivity"] != observation.sensitivity
            or bool(existing["active"]) != bool(observation.active)
        )
        if not changed:
            return existing["id"], False
        with self.conn:
            self.conn.execute(
                """
                UPDATE observations SET
                    source_uri = ?, occurred_at = ?, collected_at = ?, content_hash = ?,
                    text_redacted = ?, metadata = ?, sensitivity = ?, active = ?
                WHERE id = ?
                """,
                (
                    observation.source_uri,
                    occurred_iso,
                    collected_iso,
                    observation.content_hash,
                    observation.text_redacted,
                    metadata_json,
                    observation.sensitivity,
                    1 if observation.active else 0,
                    existing["id"],
                ),
            )
        return existing["id"], True

    def deactivate_observations(self, ids: list[str]) -> int:
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        with self.conn:
            cursor = self.conn.execute(
                f"UPDATE observations SET active = 0 WHERE id IN ({placeholders}) AND active = 1",
                ids,
            )
        return int(cursor.rowcount)

    def get_observation(self, obs_id: str) -> Observation | None:
        row = self.conn.execute("SELECT * FROM observations WHERE id = ?", (obs_id,)).fetchone()
        return self._row_to_observation(row) if row else None

    def list_observations(
        self, active_only: bool = True, source_type: str | None = None
    ) -> list[Observation]:
        clauses = []
        params: list[Any] = []
        if active_only:
            clauses.append("active = 1")
        if source_type:
            clauses.append("source_type = ?")
            params.append(source_type)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.conn.execute(
            f"SELECT * FROM observations {where} ORDER BY collected_at, id", params
        ).fetchall()
        return [self._row_to_observation(row) for row in rows]

    def list_observation_ids_before(self, cutoff_iso: str) -> list[str]:
        rows = self.conn.execute(
            """
            SELECT id FROM observations
            WHERE COALESCE(occurred_at, collected_at) < ?
            ORDER BY id
            """,
            (cutoff_iso,),
        ).fetchall()
        return [row["id"] for row in rows]

    def delete_observations_before(self, cutoff_iso: str) -> list[str]:
        rows = self.conn.execute(
            """
            SELECT id FROM observations
            WHERE COALESCE(occurred_at, collected_at) < ?
            """,
            (cutoff_iso,),
        ).fetchall()
        ids = [row["id"] for row in rows]
        if ids:
            placeholders = ",".join("?" for _ in ids)
            with self.conn:
                self.conn.execute(f"DELETE FROM observations WHERE id IN ({placeholders})", ids)
        return ids

    def _row_to_observation(self, row: sqlite3.Row) -> Observation:
        return Observation(
            id=row["id"],
            source_type=row["source_type"],
            source_id=row["source_id"],
            source_uri=row["source_uri"],
            occurred_at=parse_iso(row["occurred_at"]),
            collected_at=parse_iso(row["collected_at"]) or datetime.now().astimezone(),
            content_hash=row["content_hash"],
            text_redacted=row["text_redacted"],
            metadata=json.loads(row["metadata"] or "{}"),
            sensitivity=row["sensitivity"],
            active=bool(row["active"]),
        )

    # ---- opportunities ------------------------------------------------
    def get_opportunity(self, opp_id: str) -> Opportunity | None:
        row = self.conn.execute("SELECT * FROM opportunities WHERE id = ?", (opp_id,)).fetchone()
        if row is None:
            return None
        return self._row_to_opportunity(row)

    def find_by_fingerprint(self, fingerprint: str) -> Opportunity | None:
        row = self.conn.execute(
            "SELECT * FROM opportunities WHERE fingerprint = ?", (fingerprint,)
        ).fetchone()
        return self._row_to_opportunity(row) if row else None

    def list_opportunities(
        self, status: Status | str | None = None, include_invalid: bool = True
    ) -> list[Opportunity]:
        clauses = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status.value if isinstance(status, Status) else str(status))
        if not include_invalid:
            clauses.append("status != 'invalidated'")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.conn.execute(
            f"SELECT * FROM opportunities {where} ORDER BY score DESC, confidence DESC, id",
            params,
        ).fetchall()
        return [self._row_to_opportunity(row) for row in rows]

    def insert_opportunity(self, opportunity: Opportunity) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO opportunities (
                    id, category, title, problem, proposal, rationale, next_action,
                    confidence, impact, relevance, effort, novelty, score, fingerprint,
                    status, created_at, updated_at, content_hash, notified_hash,
                    snoozed_until, resolved_at, evidence_valid
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    opportunity.id,
                    opportunity.category.value,
                    opportunity.title,
                    opportunity.problem,
                    opportunity.proposal,
                    opportunity.rationale,
                    opportunity.next_action,
                    opportunity.confidence,
                    opportunity.impact,
                    opportunity.relevance,
                    opportunity.effort,
                    opportunity.novelty,
                    opportunity.score,
                    opportunity.fingerprint,
                    opportunity.status.value,
                    to_iso(opportunity.created_at),
                    to_iso(opportunity.updated_at),
                    opportunity.content_hash,
                    opportunity.notified_hash,
                    to_iso(opportunity.snoozed_until),
                    to_iso(opportunity.resolved_at),
                    1 if opportunity.evidence_valid else 0,
                ),
            )
            self._write_evidence(opportunity.id, opportunity.evidence)

    def update_opportunity(self, opportunity: Opportunity) -> None:
        with self.conn:
            self.conn.execute(
                """
                UPDATE opportunities SET
                    category = ?, title = ?, problem = ?, proposal = ?, rationale = ?,
                    next_action = ?, confidence = ?, impact = ?, relevance = ?, effort = ?,
                    novelty = ?, score = ?, fingerprint = ?, status = ?, created_at = ?,
                    updated_at = ?, content_hash = ?, notified_hash = ?, snoozed_until = ?,
                    resolved_at = ?, evidence_valid = ?
                WHERE id = ?
                """,
                (
                    opportunity.category.value,
                    opportunity.title,
                    opportunity.problem,
                    opportunity.proposal,
                    opportunity.rationale,
                    opportunity.next_action,
                    opportunity.confidence,
                    opportunity.impact,
                    opportunity.relevance,
                    opportunity.effort,
                    opportunity.novelty,
                    opportunity.score,
                    opportunity.fingerprint,
                    opportunity.status.value,
                    to_iso(opportunity.created_at),
                    to_iso(opportunity.updated_at),
                    opportunity.content_hash,
                    opportunity.notified_hash,
                    to_iso(opportunity.snoozed_until),
                    to_iso(opportunity.resolved_at),
                    1 if opportunity.evidence_valid else 0,
                    opportunity.id,
                ),
            )
            self._write_evidence(opportunity.id, opportunity.evidence)

    def set_evidence(self, opportunity_id: str, evidence: list[Evidence]) -> None:
        with self.conn:
            self._write_evidence(opportunity_id, evidence)

    def _write_evidence(self, opportunity_id: str, evidence: list[Evidence]) -> None:
        self.conn.execute("DELETE FROM opportunity_evidence WHERE opportunity_id = ?", (opportunity_id,))
        for item in evidence:
            self.conn.execute(
                """
                INSERT OR REPLACE INTO opportunity_evidence
                    (opportunity_id, observation_id, locator, quote, content_hash)
                VALUES (?, ?, ?, ?, ?)
                """,
                (opportunity_id, item.observation_id, item.locator, item.quote, item.content_hash),
            )

    def _row_to_opportunity(self, row: sqlite3.Row) -> Opportunity:
        evidence_rows = self.conn.execute(
            """
            SELECT observation_id, locator, quote, content_hash
            FROM opportunity_evidence WHERE opportunity_id = ?
            ORDER BY locator, observation_id
            """,
            (row["id"],),
        ).fetchall()
        evidence = [
            Evidence(
                observation_id=item["observation_id"],
                locator=item["locator"],
                quote=item["quote"],
                content_hash=item["content_hash"],
            )
            for item in evidence_rows
        ]
        return Opportunity(
            id=row["id"],
            category=row["category"],
            title=row["title"],
            problem=row["problem"],
            proposal=row["proposal"],
            rationale=row["rationale"],
            next_action=row["next_action"],
            evidence=evidence,
            confidence=row["confidence"],
            impact=row["impact"],
            relevance=row["relevance"],
            effort=row["effort"],
            novelty=row["novelty"],
            score=row["score"],
            fingerprint=row["fingerprint"],
            status=Status(row["status"]),
            created_at=parse_iso(row["created_at"]) or datetime.now().astimezone(),
            updated_at=parse_iso(row["updated_at"]) or datetime.now().astimezone(),
            content_hash=row["content_hash"],
            notified_hash=row["notified_hash"],
            snoozed_until=parse_iso(row["snoozed_until"]),
            resolved_at=parse_iso(row["resolved_at"]),
            evidence_valid=bool(row["evidence_valid"]),
        )

    # ---- feedback -----------------------------------------------------
    def add_feedback(self, feedback: Feedback) -> int:
        with self.conn:
            cursor = self.conn.execute(
                """
                INSERT INTO feedback(opportunity_id, decision, reason, snoozed_until, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    feedback.opportunity_id,
                    feedback.decision.value,
                    feedback.reason,
                    to_iso(feedback.snoozed_until),
                    to_iso(feedback.created_at),
                ),
            )
        return int(cursor.lastrowid)

    def list_feedback(self, opportunity_id: str) -> list[Feedback]:
        rows = self.conn.execute(
            "SELECT * FROM feedback WHERE opportunity_id = ? ORDER BY id", (opportunity_id,)
        ).fetchall()
        return [
            Feedback(
                id=row["id"],
                opportunity_id=row["opportunity_id"],
                decision=row["decision"],
                reason=row["reason"],
                snoozed_until=parse_iso(row["snoozed_until"]),
                created_at=parse_iso(row["created_at"]) or datetime.now().astimezone(),
            )
            for row in rows
        ]

    # ---- scan runs / exports ------------------------------------------
    def save_scan_run(self, run: ScanRun) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT OR REPLACE INTO scan_runs (
                    id, started_at, ended_at, source_status, observation_count,
                    analyzer_status, warning_count, config_version, prompt_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run.id,
                    to_iso(run.started_at),
                    to_iso(run.ended_at),
                    canonical_json(run.source_status),
                    run.observation_count,
                    run.analyzer_status,
                    run.warning_count,
                    run.config_version,
                    run.prompt_version,
                ),
            )

    def latest_scan_run(self) -> ScanRun | None:
        row = self.conn.execute("SELECT * FROM scan_runs ORDER BY ended_at DESC, id DESC LIMIT 1").fetchone()
        if row is None:
            return None
        return ScanRun(
            id=row["id"],
            started_at=parse_iso(row["started_at"]) or datetime.now().astimezone(),
            ended_at=parse_iso(row["ended_at"]) or datetime.now().astimezone(),
            source_status=json.loads(row["source_status"] or "{}"),
            observation_count=row["observation_count"],
            analyzer_status=row["analyzer_status"],
            warning_count=row["warning_count"],
            config_version=row["config_version"],
            prompt_version=row["prompt_version"],
        )

    def latest_successful_scan_run(self) -> ScanRun | None:
        rows = self.conn.execute("SELECT * FROM scan_runs ORDER BY ended_at DESC, id DESC").fetchall()
        for row in rows:
            source_status = json.loads(row["source_status"] or "{}")
            if row["analyzer_status"] != "success":
                continue
            if any(not status.get("ok", False) for status in source_status.values()):
                continue
            return ScanRun(
                id=row["id"],
                started_at=parse_iso(row["started_at"]) or datetime.now().astimezone(),
                ended_at=parse_iso(row["ended_at"]) or datetime.now().astimezone(),
                source_status=source_status,
                observation_count=row["observation_count"],
                analyzer_status=row["analyzer_status"],
                warning_count=row["warning_count"],
                config_version=row["config_version"],
                prompt_version=row["prompt_version"],
            )
        return None

    def add_export(self, export: Export) -> int:
        with self.conn:
            cursor = self.conn.execute(
                """
                INSERT INTO exports(run_id, created_at, opportunity_ids, delivery_channel, content_hash)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    export.run_id,
                    to_iso(export.created_at),
                    canonical_json(export.opportunity_ids),
                    export.delivery_channel,
                    export.content_hash,
                ),
            )
        return int(cursor.lastrowid)

    def list_exports(self, delivery_prefix: str | None = None) -> list[Export]:
        if delivery_prefix:
            rows = self.conn.execute(
                "SELECT * FROM exports WHERE delivery_channel LIKE ? ORDER BY id",
                (delivery_prefix + "%",),
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM exports ORDER BY id").fetchall()
        return [
            Export(
                id=row["id"],
                run_id=row["run_id"],
                created_at=parse_iso(row["created_at"]) or datetime.now().astimezone(),
                opportunity_ids=json.loads(row["opportunity_ids"] or "[]"),
                delivery_channel=row["delivery_channel"],
                content_hash=row["content_hash"],
            )
            for row in rows
        ]

    # ---- checkpoints / meta -------------------------------------------
    def get_checkpoint(self, source_type: str, source_key: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT cursor FROM checkpoints WHERE source_type = ? AND source_key = ?",
            (source_type, source_key),
        ).fetchone()
        return json.loads(row["cursor"]) if row else None

    def get_checkpoints(self, source_type: str) -> dict[str, dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT source_key, cursor FROM checkpoints WHERE source_type = ?", (source_type,)
        ).fetchall()
        return {row["source_key"]: json.loads(row["cursor"]) for row in rows}

    def set_checkpoint(
        self, source_type: str, source_key: str, cursor: dict[str, Any], updated_at: datetime
    ) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT OR REPLACE INTO checkpoints(source_type, source_key, cursor, updated_at)
                VALUES (?, ?, ?, ?)
                """,
                (source_type, source_key, canonical_json(cursor), to_iso(updated_at)),
            )

    def get_meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, value))

    def delete_meta(self, key: str) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM meta WHERE key = ?", (key,))

    def duplicate_observation_groups(self, source_type: str | None = None) -> list[list[Observation]]:
        """Return active observation groups sharing redacted content across sources."""
        clauses = ["active = 1"]
        params: list[Any] = []
        if source_type is not None:
            clauses.append("source_type = ?")
            params.append(source_type)
        where = " AND ".join(clauses)
        rows = self.conn.execute(
            f"""
            SELECT content_hash FROM observations
            WHERE {where}
            GROUP BY content_hash
            HAVING COUNT(*) > 1
            ORDER BY COUNT(*) DESC, content_hash
            """,
            params,
        ).fetchall()
        groups: list[list[Observation]] = []
        for row in rows:
            query_params: list[Any] = [row["content_hash"]]
            group_clause = "content_hash = ? AND active = 1"
            if source_type is not None:
                group_clause += " AND source_type = ?"
                query_params.append(source_type)
            items = self.conn.execute(
                f"SELECT * FROM observations WHERE {group_clause} ORDER BY source_id",
                query_params,
            ).fetchall()
            observations = [self._row_to_observation(item) for item in items]
            if len({item.source_id for item in observations}) > 1:
                groups.append(observations)
        return groups

    # ---- agent-hub outbox ---------------------------------------------
    def get_hub_outbox(self, item_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM hub_outbox WHERE item_id = ?", (item_id,)).fetchone()
        if row is None:
            return None
        return {key: row[key] for key in row.keys()}

    def list_hub_outbox(self) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM hub_outbox ORDER BY item_id").fetchall()
        return [{key: row[key] for key in row.keys()} for row in rows]

    def add_hub_outbox(
        self,
        *,
        item_id: str,
        created_at: datetime,
        opportunity_id: str,
        kind: str,
        contract_version: str,
        content_hash: str,
        path: str,
    ) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT OR REPLACE INTO hub_outbox(
                    item_id, created_at, opportunity_id, kind, contract_version, content_hash, path
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item_id,
                    to_iso(created_at),
                    opportunity_id,
                    kind,
                    contract_version,
                    content_hash,
                    path,
                ),
            )

    def clear_all_data(self) -> None:
        with self.conn:
            for table in (
                "opportunity_evidence",
                "feedback",
                "exports",
                "hub_outbox",
                "opportunities",
                "observations",
                "scan_runs",
                "checkpoints",
                "meta",
            ):
                self.conn.execute(f"DELETE FROM {table}")
