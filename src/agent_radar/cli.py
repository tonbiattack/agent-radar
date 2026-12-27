"""Command line interface for agent-radar."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import typer

from .analysis.external import format_external_preview
from .analysis.validation import AnalysisValidationError
from .config import (
    AppConfig,
    config_for_cli,
    default_config_path,
    default_config_toml,
    default_data_dir,
    load_config,
    resolve_data_dir,
)
from .integrations.agent_hub import AgentHubContractError, run_agent_hub_outbox
from .models import Decision, Status
from .oss import OSSDiscoveryError, run_oss_search
from .output.digest import EMPTY_MESSAGE
from .output.handoff import HandoffError, write_handoff
from .ranking.scoring import confidence_label, effort_label
from .ranking.service import ApplyStats, apply_feedback, evidence_is_valid
from .schedule import RunLock, RunLockedError
from .service import (
    ScanOutcome,
    analyze_import,
    analyze_prepare,
    collect_sources,
    doctor_info,
    dump_json,
    open_database,
    prepare_analysis,
    purge_data,
    record_run,
    run_digest,
    run_handoff,
    run_mock_analysis,
    scan_external,
    scan_mock,
)
from .storage import Database
from .util import utcnow

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Local-first radar for repeated friction, automation candidates, and unresolved work.",
)


@dataclass
class CliOptions:
    config: Path | None = None
    data_dir: Path | None = None


@dataclass
class Runtime:
    config: AppConfig
    config_path: Path
    data_dir: Path
    db: Database


def _configure_output() -> None:
    """Avoid crashing when external data contains characters the console cannot encode."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(errors="replace")
        except (AttributeError, ValueError):
            continue


def _fail(message: str, code: int = 1) -> None:
    typer.echo(f"error: {message}", err=True)
    raise typer.Exit(code)


@app.callback()
def main(
    ctx: typer.Context,
    config: Path | None = typer.Option(
        None,
        "--config",
        "-c",
        envvar="AGENT_RADAR_CONFIG",
        help="Path to config.toml (default: platform config directory).",
    ),
    data_dir: Path | None = typer.Option(
        None,
        "--data-dir",
        envvar="AGENT_RADAR_DATA_DIR",
        help="Override the data directory for this command.",
    ),
) -> None:
    _configure_output()
    ctx.obj = CliOptions(config=config, data_dir=data_dir)


def _runtime(ctx: typer.Context) -> Runtime:
    options: CliOptions = ctx.obj if isinstance(ctx.obj, CliOptions) else CliOptions()
    try:
        config, config_path = load_config(options.config)
        if options.data_dir is not None:
            config = config_for_cli(config, options.data_dir)
        data_dir = resolve_data_dir(config)
        data_dir.mkdir(parents=True, exist_ok=True)
        db = open_database(config)
    except Exception as exc:
        _fail(f"failed to initialize: {exc}")
        raise typer.Exit(1) from exc
    return Runtime(config=config, config_path=config_path, data_dir=data_dir, db=db)


@contextmanager
def _open_runtime(ctx: typer.Context) -> Iterator[Runtime]:
    runtime = _runtime(ctx)
    try:
        yield runtime
    finally:
        runtime.db.close()


def _print_stats(stats: ApplyStats) -> None:
    typer.echo(
        "analysis: "
        f"created={stats.created} updated={stats.updated} suppressed={stats.suppressed} "
        f"unchanged={stats.unchanged} below_threshold={stats.below_threshold} "
        f"reopened={stats.reopened}"
    )


def _echo_text(text: str) -> None:
    typer.echo(text, nl=not text.endswith("\n"))


def _scan_payload(outcome: ScanOutcome) -> dict:
    return {
        "run": outcome.run.model_dump(mode="json"),
        "source_status": outcome.source_status,
        "observation_count": outcome.observation_count,
        "analyzer_status": outcome.analyzer_status,
        "stats": asdict(outcome.stats) if outcome.stats is not None else None,
        "error": outcome.error,
        "preview": outcome.preview,
    }


def _print_scan(outcome: ScanOutcome, json_output: bool) -> None:
    if json_output:
        typer.echo(dump_json(_scan_payload(outcome)))
        return
    typer.echo(
        f"scan: analyzer={outcome.analyzer_status} observations={outcome.observation_count} "
        f"warnings={outcome.run.warning_count}"
    )
    for source, status in outcome.source_status.items():
        typer.echo(
            f"{source}: ok={status.get('ok')} observations={status.get('observations')} "
            f"warnings={len(status.get('warnings', []))} errors={len(status.get('errors', []))}"
        )
        for warning in status.get("warnings", []):
            typer.echo(f"  warning: {warning}")
        for error in status.get("errors", []):
            typer.echo(f"  error: {error}")
    if outcome.stats is not None:
        _print_stats(outcome.stats)
    if outcome.error:
        typer.echo(f"error: {outcome.error}", err=True)


@app.command()
def init(
    ctx: typer.Context,
    force: bool = typer.Option(False, "--force", help="Overwrite an existing config file."),
) -> None:
    """Create config.toml and the SQLite database."""
    options: CliOptions = ctx.obj if isinstance(ctx.obj, CliOptions) else CliOptions()
    config_path = (options.config or default_config_path()).expanduser().resolve()
    existing: AppConfig | None = None
    if config_path.exists():
        try:
            existing, _ = load_config(config_path)
        except Exception as exc:
            if not force:
                _fail(f"existing config is invalid: {exc}")
    if options.data_dir is not None:
        target_data_dir = options.data_dir.expanduser().resolve()
    elif existing is not None:
        target_data_dir = resolve_data_dir(existing)
    else:
        target_data_dir = default_data_dir()
    if config_path.exists() and not force:
        if options.data_dir is not None and resolve_data_dir(existing) != target_data_dir:  # type: ignore[arg-type]
            _fail("config already exists with a different data_dir; use --force to rewrite it")
    try:
        target_data_dir.mkdir(parents=True, exist_ok=True)
        wrote = False
        if not config_path.exists() or force:
            config_path.parent.mkdir(parents=True, exist_ok=True)
            data_dir_arg = str(target_data_dir) if (options.data_dir is not None or force) else None
            config_path.write_text(default_config_toml(data_dir_arg), encoding="utf-8")
            wrote = True
        db = Database(target_data_dir / "agent-radar.db")
        schema_version = db.schema_version()
        db.close()
    except Exception as exc:
        _fail(f"init failed: {exc}")
    if wrote:
        state = "created" if not existing else "overwritten"
    else:
        state = "already exists (left unchanged; use --force to rewrite)"
    typer.echo(f"config: {config_path} ({state})")
    typer.echo(f"data dir: {target_data_dir}")
    typer.echo(f"database: {target_data_dir / 'agent-radar.db'} (schema {schema_version})")


@app.command()
def doctor(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """Check configuration, storage, and collector prerequisites."""
    with _open_runtime(ctx) as runtime:
        info = doctor_info(runtime.config, runtime.config_path, runtime.db)
    if json_output:
        typer.echo(dump_json(info))
        return
    for key in (
        "config_path",
        "config_exists",
        "config_version",
        "data_dir",
        "database",
        "data_dir_writable",
        "schema_version",
        "timezone",
        "observations",
        "opportunities",
        "scan_runs",
        "exports",
        "latest_scan_status",
    ):
        typer.echo(f"{key}: {info[key]}")
    local = info["local_collector"]
    typer.echo(
        "local collector: "
        f"enabled={local['enabled']} roots={local['roots']} "
        f"existing_roots={local['existing_roots']} "
        f"sensitive_roots_allowed={local['sensitive_roots_allowed']}"
    )
    github = info["github_collector"]
    typer.echo(
        "github collector: "
        f"enabled={github['enabled']} repos={github['repos']} "
        f"token_env={github['token_env']} token_set={github['token_set']} "
        f"api_host={github['api_host']}"
    )
    external = info["external_analyzer"]
    typer.echo(
        "external analyzer: "
        f"enabled={external['enabled']} adapter={external['adapter']} "
        f"command_configured={external['command_configured']} "
        f"timeout_seconds={external['timeout_seconds']}"
    )
    oss = info["oss"]
    typer.echo(
        "oss discovery: "
        f"api_host={oss['api_host']} token_env={oss['token_env']} "
        f"token_set={oss['token_set']} limit={oss['limit']} "
        f"verify_readme={oss['verify_readme']} verify_open_issues={oss['verify_open_issues']}"
    )
    privacy = info["privacy"]
    typer.echo(
        "privacy: "
        f"allow_sensitive_sources={privacy['allow_sensitive_sources']} "
        f"retention_days={privacy['retention_days']} "
        f"max_external_chars={privacy['max_external_chars']}"
    )
    schedule = info["schedule"]
    typer.echo(
        f"schedule: daily_at={schedule['daily_at']} timezone={schedule['timezone']} "
        f"next_run={schedule['next_run']} lock_held={schedule['lock']['held']}"
    )
    auto = info["auto_research"]
    typer.echo(
        f"auto research: enabled={auto['enabled']} categories={auto['categories']} "
        f"per_scan_limit={auto['per_scan_limit']} daily_limit={auto['daily_limit']} "
        f"cache_days={auto['cache_days']} today={auto['today_count']}"
    )
    hub = info["agent_hub"]
    typer.echo(
        f"agent hub: enabled={hub['enabled']} outbox_dir={hub['outbox_dir']} "
        f"contract_version={hub['contract_version']} pending={hub['pending_count']}"
    )
    typer.echo(
        f"health: latest_partial={info['latest_scan_partial']} "
        f"duplicate_observation_groups={info['duplicate_observation_groups']} "
        f"hub_outbox={info['hub_outbox']}"
    )
    latest = info["latest_successful_scan"]
    typer.echo(
        f"review: unreviewed={info['unreviewed_opportunities']} "
        f"latest_success={latest['ended_at'] if latest else None}"
    )


@app.command()
def health(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """Report operational health and the next scheduled run."""
    with _open_runtime(ctx) as runtime:
        info = doctor_info(runtime.config, runtime.config_path, runtime.db)
    degraded = not info["data_dir_writable"] or bool(info["latest_scan_partial"])
    payload = {
        "status": "degraded" if degraded else "ok",
        "config_path": info["config_path"],
        "data_dir": info["data_dir"],
        "data_dir_writable": info["data_dir_writable"],
        "latest_scan_status": info["latest_scan_status"],
        "latest_scan_partial": info["latest_scan_partial"],
        "latest_scan": info["latest_scan"],
        "latest_successful_scan": info["latest_successful_scan"],
        "unreviewed_opportunities": info["unreviewed_opportunities"],
        "schedule": info["schedule"],
        "auto_research": info["auto_research"],
        "agent_hub": info["agent_hub"],
        "duplicate_observation_groups": info["duplicate_observation_groups"],
    }
    if json_output:
        typer.echo(dump_json(payload))
    else:
        typer.echo(
            f"health: {payload['status']} latest_scan={payload['latest_scan_status']} "
            f"partial={payload['latest_scan_partial']} "
            f"data_dir_writable={payload['data_dir_writable']}"
        )
        latest_success = payload["latest_successful_scan"]
        typer.echo(
            f"review: unreviewed={payload['unreviewed_opportunities']} "
            f"latest_success={latest_success['ended_at'] if latest_success else None}"
        )
        schedule = payload["schedule"]
        typer.echo(
            f"next_run: {schedule['next_run']} timezone={schedule['timezone']} "
            f"lock_held={schedule['lock']['held']}"
        )
        typer.echo(
            f"auto_research: enabled={payload['auto_research']['enabled']} "
            f"today={payload['auto_research']['today_count']}"
        )
        typer.echo(
            f"agent_hub: enabled={payload['agent_hub']['enabled']} "
            f"pending={payload['agent_hub']['pending_count']}"
        )
    if degraded:
        raise typer.Exit(1)


@app.command()
def collect(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """Collect observations without analyzing them."""
    with _open_runtime(ctx) as runtime:
        now = utcnow()
        try:
            with RunLock(runtime.data_dir / "agent-radar.lock", runtime.config.general.lock_ttl_seconds):
                outcome = collect_sources(runtime.db, runtime.config, now)
                run = record_run(
                    runtime.db,
                    runtime.config,
                    started_at=outcome.started_at,
                    ended_at=outcome.ended_at,
                    source_status=outcome.source_status,
                    observation_count=outcome.observation_count,
                    analyzer_status="skipped",
                    warning_count=outcome.warning_count,
                )
        except RunLockedError as exc:
            _fail(str(exc), 3)
    if json_output:
        typer.echo(
            dump_json(
                {
                    "run": run.model_dump(mode="json"),
                    "source_status": outcome.source_status,
                    "observation_count": outcome.observation_count,
                    "warnings": outcome.warning_count,
                }
            )
        )
        return
    typer.echo(f"collect: observations={outcome.observation_count} warnings={outcome.warning_count}")
    for source, status in outcome.source_status.items():
        typer.echo(
            f"{source}: ok={status.get('ok')} observations={status.get('observations')} "
            f"warnings={len(status.get('warnings', []))} errors={len(status.get('errors', []))}"
        )
        for warning in status.get("warnings", []):
            typer.echo(f"  warning: {warning}")
        for error in status.get("errors", []):
            typer.echo(f"  error: {error}")


@app.command()
def analyze(
    ctx: typer.Context,
    prepare: bool = typer.Option(
        False, "--prepare", help="Write an analysis input file for an external LLM."
    ),
    import_file: Path | None = typer.Option(
        None, "--import", "-i", help="Validate and apply an analysis result JSON file."
    ),
    out: Path | None = typer.Option(
        None, "--out", help="Output path for --prepare, or optional file path for digest text."
    ),
    mock: bool = typer.Option(False, "--mock", help="Run the deterministic local mock analyzer."),
) -> None:
    """Prepare, import, or mock-run analysis results."""
    if sum([prepare, import_file is not None, mock]) != 1:
        _fail("specify exactly one of --prepare, --import FILE, or --mock")
    if prepare and out is None:
        _fail("--prepare requires --out FILE")
    with _open_runtime(ctx) as runtime:
        now = utcnow()
        if prepare:
            try:
                analysis_input = analyze_prepare(runtime.db, runtime.config, out, now)
            except Exception as exc:
                _fail(f"prepare failed: {exc}")
            typer.echo(
                f"prepared: {out} input_id={analysis_input.input_id} "
                f"observations={len(analysis_input.observations)} "
                f"candidates={len(analysis_input.candidates)}"
            )
            return
        if import_file is not None:
            try:
                stats = analyze_import(runtime.db, runtime.config, import_file, now)
            except AnalysisValidationError as exc:
                _fail(f"analysis rejected: {exc}")
            except Exception as exc:
                _fail(f"import failed: {exc}")
            _print_stats(stats)
            return
        try:
            _analysis_input, stats = run_mock_analysis(runtime.db, runtime.config, now)
        except Exception as exc:
            record_run(
                runtime.db,
                runtime.config,
                started_at=now,
                ended_at=now,
                analyzer_status="failed",
                warning_count=1,
            )
            _fail(f"mock analysis failed: {exc}")
        record_run(
            runtime.db,
            runtime.config,
            started_at=now,
            ended_at=now,
            analyzer_status="success",
        )
        _print_stats(stats)


@app.command()
def scan(
    ctx: typer.Context,
    mock: bool = typer.Option(False, "--mock", help="Use the deterministic mock analyzer (default)."),
    external: bool = typer.Option(
        False, "--external", help="Send a previewed payload to the configured external analyzer."
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Confirm external sending without prompting."),
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
    scheduled: bool = typer.Option(
        False, "--scheduled", help="Non-interactive mode for cron/Task Scheduler with a run lock."
    ),
) -> None:
    """Collect sources, analyze observations, and save opportunities."""
    if mock and external:
        _fail("specify only one of --mock or --external")
    if not mock and not external:
        mock = True
    with _open_runtime(ctx) as runtime:
        now = utcnow()
        try:
            with RunLock(runtime.data_dir / "agent-radar.lock", runtime.config.general.lock_ttl_seconds):
                if mock:
                    outcome = scan_mock(runtime.db, runtime.config, now)
                    _print_scan(outcome, json_output)
                    if outcome.analyzer_status != "success":
                        raise typer.Exit(1)
                    if scheduled and outcome.partial_failure:
                        raise typer.Exit(2)
                    return
                external_config = runtime.config.analysis.external
                if not external_config.enabled or not external_config.command:
                    _fail("external analysis is not enabled or command is empty")
                if scheduled and not yes:
                    _fail("--scheduled external scan requires --yes")
                collection = collect_sources(runtime.db, runtime.config, now)
                analysis_input, state = prepare_analysis(runtime.db, runtime.config, now)
                preview = format_external_preview(runtime.config, analysis_input)
                if json_output:
                    typer.echo(preview, err=True)
                else:
                    typer.echo(preview)
                confirmed = yes
                if not confirmed and not scheduled:
                    if not sys.stdin.isatty():
                        confirmed = False
                    else:
                        confirmed = typer.confirm(
                            "Send this payload to the external analyzer?", default=False
                        )
                outcome = scan_external(
                    runtime.db,
                    runtime.config,
                    now,
                    confirmed=confirmed,
                    analysis_input=analysis_input,
                    state=state,
                    collection=collection,
                )
                _print_scan(outcome, json_output)
                if not confirmed:
                    _fail("confirmation required; pass --yes to send external data")
                if outcome.analyzer_status != "success":
                    raise typer.Exit(1)
                if scheduled and outcome.partial_failure:
                    raise typer.Exit(2)
        except RunLockedError as exc:
            _fail(str(exc), 3)


@app.command()
def digest(
    ctx: typer.Context,
    output_format: str = typer.Option("markdown", "--format", "-f", help="Output format: markdown or json."),
    out: Path | None = typer.Option(None, "--out", help="Write the digest to this file."),
) -> None:
    """Render and record a daily digest of new opportunities."""
    if output_format not in {"markdown", "json"}:
        _fail("--format must be markdown or json")
    with _open_runtime(ctx) as runtime:
        result = run_digest(runtime.db, runtime.config, utcnow(), output_format)
    if out is not None:
        path = out.expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(result.text, encoding="utf-8")
        _echo_text(result.text)
        typer.echo(f"wrote: {path}")
    else:
        _echo_text(result.text)
    if result.empty and EMPTY_MESSAGE not in result.text:
        _fail("internal error: empty digest message missing")


@app.command("list")
def list_opportunities(
    ctx: typer.Context,
    status: str | None = typer.Option(None, "--status", help="Filter by status."),
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """List opportunities."""
    status_value: Status | None = None
    if status is not None:
        try:
            status_value = Status(status)
        except ValueError:
            _fail(f"unknown status: {status}")
    with _open_runtime(ctx) as runtime:
        now = utcnow()
        from .ranking.service import apply_time_transitions, revalidate_opportunities

        apply_time_transitions(runtime.db, now)
        revalidate_opportunities(runtime.db, now)
        items = runtime.db.list_opportunities(status=status_value)
    if json_output:
        typer.echo(dump_json([item.model_dump(mode="json") for item in items]))
        return
    if not items:
        typer.echo("該当する提案はありません")
        return
    for item in items:
        typer.echo(f"{item.id}\t{item.status}\t{item.score:.1f}\t{item.category}\t{item.title}")


@app.command()
def show(
    ctx: typer.Context,
    opportunity_id: str = typer.Argument(..., help="Opportunity id."),
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """Show one opportunity and its evidence."""
    with _open_runtime(ctx) as runtime:
        now = utcnow()
        from .ranking.service import apply_time_transitions, revalidate_opportunities

        apply_time_transitions(runtime.db, now)
        revalidate_opportunities(runtime.db, now)
        opportunity = runtime.db.get_opportunity(opportunity_id)
        if opportunity is None:
            _fail(f"opportunity not found: {opportunity_id}")
        valid = evidence_is_valid(runtime.db, opportunity)
        evidence_rows = []
        for evidence in opportunity.evidence:
            observation = runtime.db.get_observation(evidence.observation_id)
            evidence_rows.append(
                {
                    "observation_id": evidence.observation_id,
                    "locator": evidence.locator,
                    "content_hash": evidence.content_hash,
                    "quote": evidence.quote,
                    "valid": bool(
                        observation
                        and observation.active
                        and observation.content_hash == evidence.content_hash
                    ),
                }
            )
    if json_output:
        typer.echo(
            dump_json(
                {
                    "opportunity": opportunity.model_dump(mode="json"),
                    "evidence_valid": valid,
                    "evidence": evidence_rows,
                }
            )
        )
        return
    typer.echo(f"id: {opportunity.id}")
    typer.echo(f"status: {opportunity.status}")
    typer.echo(f"category: {opportunity.category}")
    typer.echo(f"title: {opportunity.title}")
    typer.echo(f"problem: {opportunity.problem}")
    typer.echo(f"proposal: {opportunity.proposal}")
    typer.echo(f"why now: {opportunity.rationale}")
    typer.echo(f"next action: {opportunity.next_action}")
    typer.echo(f"effort: {opportunity.effort:.2f} ({effort_label(opportunity.effort)})")
    typer.echo(f"confidence: {opportunity.confidence:.2f} ({confidence_label(opportunity.confidence)})")
    typer.echo(f"score: {opportunity.score:.2f}")
    typer.echo(f"evidence valid: {valid}")
    if opportunity.snoozed_until:
        typer.echo(f"snoozed until: {opportunity.snoozed_until.isoformat()}")
    if opportunity.resolved_at:
        typer.echo(f"resolved at: {opportunity.resolved_at.isoformat()}")
    typer.echo("evidence:")
    for row in evidence_rows:
        typer.echo(f"  - valid={row['valid']} observation={row['observation_id']} locator={row['locator']}")
        typer.echo(f"    {row['quote']}")


def _parse_until(value: str, timezone_name: str) -> datetime:
    text = value.strip()
    if len(text) == 10:
        day = date.fromisoformat(text)
        local = datetime.combine(day, time(23, 59, 59), tzinfo=ZoneInfo(timezone_name))
        return local.astimezone(UTC)
    parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo(timezone_name))
    return parsed.astimezone(UTC)


@app.command()
def feedback(
    ctx: typer.Context,
    opportunity_id: str = typer.Argument(..., help="Opportunity id."),
    decision: str = typer.Option(..., "--decision", "-d", help="accepted, rejected, snoozed, or resolved."),
    reason: str | None = typer.Option(None, "--reason", help="Optional feedback note."),
    until: str | None = typer.Option(
        None, "--until", help="Snooze until this local date (YYYY-MM-DD) or ISO datetime."
    ),
) -> None:
    """Record feedback for an opportunity."""
    try:
        decision_value = Decision(decision)
    except ValueError:
        _fail(f"unknown decision: {decision}")
    if decision_value == Decision.snoozed and until is None:
        _fail("--until is required for snoozed")
    if decision_value != Decision.snoozed and until is not None:
        _fail("--until is only valid for snoozed")
    with _open_runtime(ctx) as runtime:
        now = utcnow()
        try:
            snoozed_until = (
                _parse_until(until, runtime.config.general.timezone) if until is not None else None
            )
        except ValueError as exc:
            _fail(f"invalid --until: {exc}")
        try:
            opportunity = apply_feedback(
                runtime.db,
                runtime.config,
                opportunity_id,
                decision_value,
                reason,
                snoozed_until,
                now,
            )
        except ValueError as exc:
            _fail(str(exc))
    typer.echo(f"feedback: {opportunity.id} -> {opportunity.status}")
    if opportunity.snoozed_until:
        typer.echo(f"snoozed until: {opportunity.snoozed_until.isoformat()}")


@app.command()
def deliveries(
    ctx: typer.Context,
    channel: str | None = typer.Option(
        None, "--channel", help="Only show delivery channels starting with this prefix."
    ),
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """List recorded handoff and digest delivery history."""
    with _open_runtime(ctx) as runtime:
        exports = runtime.db.list_exports(channel)
    if json_output:
        typer.echo(dump_json([item.model_dump(mode="json") for item in exports]))
        return
    if not exports:
        typer.echo("配信履歴はありません")
        return
    for item in exports:
        ids = ",".join(item.opportunity_ids) if item.opportunity_ids else "-"
        typer.echo(
            f"{item.id}\t{item.created_at.isoformat()}\t{item.delivery_channel}\t"
            f"{item.content_hash[:12]}\t{ids}"
        )


@app.command()
def handoff(
    ctx: typer.Context,
    opportunity_id: str = typer.Argument(..., help="Accepted opportunity id."),
    out: Path | None = typer.Option(None, "--out", help="Write the handoff text to this file."),
) -> None:
    """Render a local implementation handoff for an accepted opportunity."""
    with _open_runtime(ctx) as runtime:
        try:
            text, _length = run_handoff(runtime.db, opportunity_id, utcnow())
        except HandoffError as exc:
            _fail(str(exc))
    if out is not None:
        path = out.expanduser()
        write_handoff(text, path)
        typer.echo(f"wrote handoff: {path}")
    else:
        _echo_text(text)


@app.command()
def purge(
    ctx: typer.Context,
    older_than_days: int | None = typer.Option(
        None, "--older-than-days", help="Delete observations older than this many days."
    ),
    all_data: bool = typer.Option(False, "--all", help="Delete all data (schema is kept)."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Confirm deletion."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Report what would be deleted."),
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """Delete observations and invalidate opportunities that depended on them."""
    if all_data and older_than_days is not None:
        _fail("use either --all or --older-than-days, not both")
    if older_than_days is not None and older_than_days < 0:
        _fail("--older-than-days must be non-negative")
    if all_data and not yes and not dry_run:
        _fail("purge --all requires --yes")
    with _open_runtime(ctx) as runtime:
        result = purge_data(
            runtime.db,
            runtime.config,
            utcnow(),
            older_than_days=older_than_days,
            all_data=all_data,
            dry_run=dry_run,
        )
    if json_output:
        typer.echo(dump_json(result))
        return
    if result["mode"] == "all":
        typer.echo(f"purge all: dry_run={result['dry_run']}")
        for table, count in result["counts"].items():
            typer.echo(f"  {table}: {count}")
    else:
        if result["dry_run"]:
            typer.echo(
                f"purge retention (dry run): cutoff={result['cutoff']} observations={result['observations']}"
            )
        else:
            typer.echo(
                f"purge retention: cutoff={result['cutoff']} "
                f"observations_deleted={result['observations_deleted']} "
                f"opportunities_invalidated={result['opportunities_invalidated']}"
            )


@app.command("oss-search")
def oss_search_command(
    ctx: typer.Context,
    query: str | None = typer.Argument(
        None, help="Search query. Required unless --opportunity supplies the title."
    ),
    opportunity_id: str | None = typer.Option(
        None, "--opportunity", help="Use this opportunity's title as the search query."
    ),
    limit: int | None = typer.Option(None, "--limit", help="Number of repositories (1-10)."),
    save: bool = typer.Option(
        True, "--save/--no-save", help="Store observations and create/update an opportunity."
    ),
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """Search public GitHub repositories and compare them without creating issues or PRs."""
    if query is None and opportunity_id is None:
        _fail("QUERY or --opportunity is required")
    if limit is not None and not 1 <= limit <= 10:
        _fail("--limit must be between 1 and 10")
    with _open_runtime(ctx) as runtime:
        try:
            outcome = run_oss_search(
                runtime.db,
                runtime.config,
                query or "",
                utcnow(),
                source_opportunity_id=opportunity_id,
                limit=limit,
                save=save,
            )
        except (OSSDiscoveryError, ValueError) as exc:
            _fail(str(exc))
    if json_output:
        typer.echo(
            dump_json(
                {
                    "query": outcome.query,
                    "candidates": outcome.candidates,
                    "report": outcome.report,
                    "observations": [item.model_dump(mode="json") for item in outcome.observations],
                    "stats": asdict(outcome.stats),
                    "opportunity_id": outcome.opportunity_id,
                }
            )
        )
        return
    _echo_text(outcome.report)
    if save and outcome.candidates:
        _print_stats(outcome.stats)
        if outcome.opportunity_id:
            typer.echo(f"opportunity: {outcome.opportunity_id}")


@app.command("agent-hub")
def agent_hub_command(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """Write review candidates and approved execution requests to the local agent-hub outbox."""
    with _open_runtime(ctx) as runtime:
        try:
            outcome = run_agent_hub_outbox(runtime.db, runtime.config, utcnow())
        except AgentHubContractError as exc:
            _fail(str(exc))
    payload = {
        "outbox_dir": str(outcome.outbox_dir),
        "written": len(outcome.items_written),
        "existing": len(outcome.items_existing),
        "skipped": outcome.items_skipped,
        "items_written": outcome.items_written,
        "items_existing": outcome.items_existing,
    }
    if json_output:
        typer.echo(dump_json(payload))
        return
    typer.echo(
        f"agent-hub outbox: {outcome.outbox_dir} "
        f"written={payload['written']} existing={payload['existing']} skipped={payload['skipped']}"
    )
    for item_id in outcome.items_written:
        typer.echo(f"  written: {item_id}")
    for item_id in outcome.items_existing:
        typer.echo(f"  existing: {item_id}")


if __name__ == "__main__":
    app()
