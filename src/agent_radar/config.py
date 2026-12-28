"""Configuration loading, validation and platform-aware defaults."""

from __future__ import annotations

import json
import os
import re
import tomllib
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .models import Category
from .util import canonical_json, sha256_text

# Heuristic filename guards for commonly sensitive personal/work topics.  They
# are intentionally replaceable via collectors.local.exclude_globs, and should
# be combined with separate sensitive roots for stronger separation.
DEFAULT_LOCAL_EXCLUDE_GLOBS = [
    "*health*",
    "*medical*",
    "*garmin*",
    "*finance*",
    "*financial*",
    "*bank*",
    "*tax*",
    "*salary*",
    "*payroll*",
    "*invoice*",
    "*insurance*",
    "*健康*",
    "*医療*",
    "*病院*",
    "*金融*",
    "*家計*",
    "*給与*",
    "*確定申告*",
    "*保険*",
    "*勤務*",
    "*仕事*",
    "*会社*",
    "*職場*",
    "*転職*",
]


class ScoreWeights(BaseModel):
    model_config = ConfigDict(extra="forbid")

    impact: float = 0.30
    relevance: float = 0.25
    confidence: float = 0.20
    novelty: float = 0.15
    effort: float = 0.10

    @model_validator(mode="after")
    def _sum_to_one(self) -> ScoreWeights:
        weights = (self.impact, self.relevance, self.confidence, self.novelty, self.effort)
        if any(value < 0 for value in weights):
            raise ValueError("analysis.weights values must be >= 0")
        total = sum(weights)
        if abs(total - 1.0) > 1e-6:
            raise ValueError(f"analysis.weights must sum to 1.0 (got {total})")
        return self


class LocalRootConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str
    sensitivity: Literal["normal", "sensitive"] = "normal"

    @field_validator("path")
    @classmethod
    def _path_not_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("collectors.local.roots[].path must not be empty")
        return value


class LocalCollectorConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    roots: list[LocalRootConfig] = Field(default_factory=list)
    extensions: list[str] = Field(default_factory=lambda: [".md", ".markdown", ".jsonl"])
    exclude_globs: list[str] = Field(default_factory=lambda: list(DEFAULT_LOCAL_EXCLUDE_GLOBS))
    max_file_bytes: int = Field(default=1_000_000, ge=1)
    max_observation_chars: int = Field(default=4000, ge=100)
    skip_generated_files: bool = True

    @field_validator("roots", mode="before")
    @classmethod
    def _coerce_roots(cls, value: object) -> object:
        if value is None:
            return []
        if not isinstance(value, list):
            return value
        normalized = []
        for item in value:
            normalized.append({"path": item} if isinstance(item, str) else item)
        return normalized

    @field_validator("extensions")
    @classmethod
    def _normalize_extensions(cls, value: list[str]) -> list[str]:
        result: list[str] = []
        for ext in value:
            if not ext.startswith("."):
                ext = "." + ext
            result.append(ext.lower())
        return result


class GitHubCollectorConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    repos: list[str] = Field(default_factory=list)
    token_env: str = "GITHUB_TOKEN"
    api_base_url: str = "https://api.github.com"
    since_days: int = Field(default=90, ge=1, le=3650)
    include_issues: bool = True
    include_prs: bool = True
    per_page: int = Field(default=100, ge=1, le=100)
    max_pages: int = Field(default=10, ge=1, le=1000)
    timeout_seconds: float = Field(default=20.0, gt=0, le=300)
    max_retries: int = Field(default=3, ge=0, le=10)
    retry_base_seconds: float = Field(default=1.0, ge=0, le=60)
    retry_max_seconds: float = Field(default=30.0, ge=0, le=300)

    @field_validator("repos")
    @classmethod
    def _validate_repos(cls, value: list[str]) -> list[str]:
        pattern = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
        seen: set[str] = set()
        result = []
        for repo in value:
            if not pattern.fullmatch(repo):
                raise ValueError(f"invalid repository in allowlist: {repo!r}")
            if repo in seen:
                continue
            seen.add(repo)
            result.append(repo)
        return result

    @field_validator("api_base_url")
    @classmethod
    def _validate_base_url(cls, value: str) -> str:
        if not (value.startswith("https://") or value.startswith("http://")):
            raise ValueError("collectors.github.api_base_url must start with http:// or https://")
        return value.rstrip("/")


class OSSDiscoveryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token_env: str = "GITHUB_TOKEN"
    api_base_url: str = "https://api.github.com"
    limit: int = Field(default=5, ge=1, le=10)
    timeout_seconds: float = Field(default=20.0, gt=0, le=300)
    max_retries: int = Field(default=3, ge=0, le=10)
    retry_base_seconds: float = Field(default=1.0, ge=0, le=60)
    retry_max_seconds: float = Field(default=30.0, ge=0, le=300)
    verify_readme: bool = True
    verify_open_issues: bool = True

    @field_validator("api_base_url")
    @classmethod
    def _validate_base_url(cls, value: str) -> str:
        if not (value.startswith("https://") or value.startswith("http://")):
            raise ValueError("collectors.oss.api_base_url must start with http:// or https://")
        return value.rstrip("/")


class AutoResearchConfig(BaseModel):
    """Automatic, opt-in OSS discovery triggered after a successful analysis."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    categories: list[str] = Field(
        default_factory=lambda: [
            Category.repeated_friction.value,
            Category.automation.value,
            Category.oss_discovery.value,
        ]
    )
    per_scan_limit: int = Field(default=1, ge=1, le=5)
    daily_limit: int = Field(default=3, ge=0, le=50)
    cache_days: int = Field(default=7, ge=0, le=365)
    max_query_chars: int = Field(default=120, ge=10, le=300)

    @field_validator("categories")
    @classmethod
    def _validate_categories(cls, value: list[str]) -> list[str]:
        valid = {item.value for item in Category}
        result: list[str] = []
        for item in value:
            if item not in valid:
                raise ValueError(f"unknown analysis.auto_research category: {item!r}")
            if item not in result:
                result.append(item)
        return result


class AgentHubIntegrationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    outbox_dir: str | None = None
    contract_version: str = "1"
    max_items: int = Field(default=20, ge=1, le=200)
    include_review_candidates: bool = True
    include_execution_requests: bool = True


class IntegrationsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_hub: AgentHubIntegrationConfig = Field(default_factory=AgentHubIntegrationConfig)


class PrivacyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    allow_sensitive_sources: bool = False
    redact_emails: bool = True
    redact_phone_numbers: bool = True
    extra_redaction_patterns: list[str] = Field(default_factory=list)
    retention_days: int = Field(default=90, ge=1, le=3650)
    max_external_chars: int = Field(default=100_000, ge=1000)

    @field_validator("extra_redaction_patterns")
    @classmethod
    def _compile_extra_patterns(cls, value: list[str]) -> list[str]:
        for pattern in value:
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"invalid privacy.extra_redaction_patterns entry: {exc}") from exc
        return value


class ExternalAnalyzerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    adapter: Literal["command", "dsh"] = "command"
    command: list[str] = Field(default_factory=list)
    timeout_seconds: float = Field(default=120.0, gt=0, le=3600)
    max_output_bytes: int = Field(default=2_000_000, ge=1000)
    env_passthrough: list[str] = Field(default_factory=list)


class AnalysisConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lookback_days: int = Field(default=30, ge=1, le=365)
    max_lookback_days: int = Field(default=90, ge=1, le=365)
    max_observations: int = Field(default=200, ge=1, le=5000)
    max_input_chars: int = Field(default=100_000, ge=1000)
    max_candidates: int = Field(default=50, ge=1, le=1000)
    max_related: int = Field(default=10, ge=0, le=100)
    min_score: float = Field(default=60.0, ge=0, le=100)
    max_daily: int = Field(default=3, ge=0, le=100)
    similarity_threshold: float = Field(default=0.8, ge=0, le=1)
    prompt_version: str = "exchange-v1"
    weights: ScoreWeights = Field(default_factory=ScoreWeights)
    external: ExternalAnalyzerConfig = Field(default_factory=ExternalAnalyzerConfig)
    auto_research: AutoResearchConfig = Field(default_factory=AutoResearchConfig)

    @model_validator(mode="after")
    def _lookback_within_max(self) -> AnalysisConfig:
        if self.lookback_days > self.max_lookback_days:
            raise ValueError("analysis.lookback_days must be <= analysis.max_lookback_days")
        return self


class GeneralConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timezone: str = "UTC"
    data_dir: str | None = None
    log_level: str = "WARNING"
    lock_ttl_seconds: int = Field(default=43200, ge=60, le=604800)
    schedule_daily_at: str | None = None

    @field_validator("timezone")
    @classmethod
    def _valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown timezone: {value!r}") from exc
        return value

    @field_validator("log_level")
    @classmethod
    def _valid_log_level(cls, value: str) -> str:
        level = value.upper()
        if level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError(f"invalid log_level: {value!r}")
        return level

    @field_validator("schedule_daily_at")
    @classmethod
    def _valid_schedule_time(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", value):
            raise ValueError("general.schedule_daily_at must use HH:MM (24-hour) format")
        return value


class CollectorsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    local: LocalCollectorConfig = Field(default_factory=LocalCollectorConfig)
    github: GitHubCollectorConfig = Field(default_factory=GitHubCollectorConfig)
    oss: OSSDiscoveryConfig = Field(default_factory=OSSDiscoveryConfig)


class AppConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    general: GeneralConfig = Field(default_factory=GeneralConfig)
    collectors: CollectorsConfig = Field(default_factory=CollectorsConfig)
    privacy: PrivacyConfig = Field(default_factory=PrivacyConfig)
    analysis: AnalysisConfig = Field(default_factory=AnalysisConfig)
    integrations: IntegrationsConfig = Field(default_factory=IntegrationsConfig)


def default_config_path() -> Path:
    if os.name == "nt":
        base = os.environ.get("APPDATA")
        if base:
            return Path(base) / "agent-radar" / "config.toml"
        return Path.home() / ".agent-radar" / "config.toml"
    base = os.environ.get("XDG_CONFIG_HOME")
    if base:
        return Path(base) / "agent-radar" / "config.toml"
    return Path.home() / ".config" / "agent-radar" / "config.toml"


def default_data_dir() -> Path:
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        if base:
            return Path(base) / "agent-radar"
        return Path.home() / ".agent-radar" / "data"
    base = os.environ.get("XDG_DATA_HOME")
    if base:
        return Path(base) / "agent-radar"
    return Path.home() / ".local" / "share" / "agent-radar"


def default_config_toml(data_dir: str | None = None) -> str:
    data_line = (
        f"data_dir = {json.dumps(data_dir, ensure_ascii=False)}" if data_dir else '# data_dir = "data"'
    )
    exclude_line = f"exclude_globs = {json.dumps(DEFAULT_LOCAL_EXCLUDE_GLOBS, ensure_ascii=False)}"
    return f"""# agent-radar configuration (generated by `agent-radar init`)
# All sources are disabled by default. Only explicit allowlists are read.

[general]
timezone = "UTC"
log_level = "WARNING"
lock_ttl_seconds = 43200
# Daily scheduled scan time in the configured timezone; used by external schedulers.
# schedule_daily_at = "09:00"
{data_line}

[collectors.local]
enabled = false
# Explicit allowlist of local roots. Relative paths resolve against this config file.
# roots = [{{ path = "notes", sensitivity = "normal" }}]
extensions = [".md", ".markdown", ".jsonl"]
{exclude_line}
max_file_bytes = 1000000
max_observation_chars = 4000
skip_generated_files = true

[collectors.github]
enabled = false
# Explicit allowlist of repositories. Read-only GET requests only.
# repos = ["owner/repo"]
token_env = "GITHUB_TOKEN"
api_base_url = "https://api.github.com"
since_days = 90
include_issues = true
include_prs = true
per_page = 100
max_pages = 10
timeout_seconds = 20.0
max_retries = 3
retry_base_seconds = 1.0
retry_max_seconds = 30.0

[collectors.oss]
# Read-only public GitHub repository search. No issue/PR creation.
token_env = "GITHUB_TOKEN"
api_base_url = "https://api.github.com"
limit = 5
timeout_seconds = 20.0
max_retries = 3
retry_base_seconds = 1.0
retry_max_seconds = 30.0
verify_readme = true
verify_open_issues = true

[analysis.auto_research]
# Opt-in public OSS discovery after a successful scan. Sends only a generalized query.
enabled = false
categories = ["repeated_friction", "automation", "oss_discovery"]
per_scan_limit = 1
daily_limit = 3
cache_days = 7
max_query_chars = 120

[integrations.agent_hub]
# Local-only outbox for agent-hub. No direct Slack/agent API calls.
enabled = false
# outbox_dir = "outbox/agent-hub"  # relative paths resolve against this config file
contract_version = "1"
max_items = 20
include_review_candidates = true
include_execution_requests = true

[privacy]
allow_sensitive_sources = false
redact_emails = true
redact_phone_numbers = true
extra_redaction_patterns = []
retention_days = 90
max_external_chars = 100000

[analysis]
lookback_days = 30
max_lookback_days = 90
max_observations = 200
max_input_chars = 100000
max_candidates = 50
max_related = 10
min_score = 60.0
max_daily = 3
similarity_threshold = 0.8
prompt_version = "exchange-v1"

[analysis.weights]
impact = 0.30
relevance = 0.25
confidence = 0.20
novelty = 0.15
effort = 0.10

[analysis.external]
enabled = false
# adapter = "command"       # command: JSON over stdin/stdout; dsh: DSH headless NDJSON
# command = ["my-analyzer"] # command example
# DSH example (verified with dsh 0.2.2-rc.5):
# adapter = "dsh"
# command = ["dsh"]         # Windows may need ["dsh.cmd"] or an absolute path
timeout_seconds = 120.0
max_output_bytes = 2000000
env_passthrough = []
"""


def _resolve_path(value: str, base: Path) -> str:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = base / path
    return str(path.resolve(strict=False))


def load_config(config_path: Path | None = None) -> tuple[AppConfig, Path]:
    """Load and resolve a config. Missing config files yield safe defaults."""
    path = (config_path or default_config_path()).expanduser()
    path = path if path.is_absolute() else (Path.cwd() / path)
    path = path.resolve(strict=False)
    if path.exists():
        try:
            with path.open("rb") as handle:
                raw = tomllib.load(handle)
        except tomllib.TOMLDecodeError as exc:
            raise ValueError(f"invalid TOML in {path}: {exc}") from exc
        config = AppConfig.model_validate(raw)
    else:
        config = AppConfig()
    base = path.parent
    if config.general.data_dir:
        config.general.data_dir = _resolve_path(config.general.data_dir, base)
    for root in config.collectors.local.roots:
        root.path = _resolve_path(root.path, base)
    if config.integrations.agent_hub.outbox_dir:
        config.integrations.agent_hub.outbox_dir = _resolve_path(
            config.integrations.agent_hub.outbox_dir, base
        )
    return config, path


def resolve_data_dir(config: AppConfig, override: Path | None = None) -> Path:
    if override is not None:
        path = override.expanduser()
        if not path.is_absolute():
            path = Path.cwd() / path
        return path.resolve(strict=False)
    if config.general.data_dir:
        return Path(config.general.data_dir)
    return default_data_dir()


def config_version(config: AppConfig) -> str:
    payload = config.model_dump(mode="json")
    return sha256_text(canonical_json(payload))


def config_for_cli(config: AppConfig, data_dir: Path | None = None) -> AppConfig:
    """Return a copy with an optional CLI data_dir override applied."""
    if data_dir is None:
        return config
    updated = config.model_copy(deep=True)
    updated.general.data_dir = str(resolve_data_dir(config, data_dir))
    return updated
