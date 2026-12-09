"""Configuration loading: Pydantic-validated YAML (non-secret) + environment secrets.

Design rules enforced here (fail-closed, see CLAUDE.md):
* ``lead-config.yaml`` holds *no* secrets and *no* team roster; unknown keys are rejected
  (``extra="forbid"``), so a hand-written ``team_members:`` list cannot sneak in.
* Any non-Ollama LLM provider is refused unless ``llm.allow_external_api`` is true.
* Leave-mode settings must be internally consistent before the app will start.
* Secrets are read only from the environment / ``.env`` as ``SecretStr`` and never logged.
"""

from __future__ import annotations

import logging
import re
from datetime import date
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_CONFIG_PATH = "config/lead-config.yaml"
DEFAULT_DB_PATH = "data/pulse_history.db"
DEFAULT_OLLAMA_BASE_URL = "http://host.docker.internal:11434"

LLMProvider = Literal["ollama", "openai", "azure_openai", "gemini", "anthropic", "openai_compatible"]
LOCAL_LLM_PROVIDERS: frozenset[str] = frozenset({"ollama"})

# Provider-specific API key fallbacks (``LLM_API_KEY`` always wins when set).
PROVIDER_KEY_ENV: dict[str, str] = {
    "openai": "OPENAI_API_KEY",
    "openai_compatible": "OPENAI_API_KEY",
    "azure_openai": "AZURE_OPENAI_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
}

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
# Alert types the notifier can turn into member check-ins (Phase 2 deterministic + Phase 3 standup alerts).
NOTIFIABLE_ALERT_TYPES = ("stall", "deadline_risk", "wip_inflation", "focus_deviation", "silent_slippage")
NotifiableAlertType = Literal["stall", "deadline_risk", "wip_inflation", "focus_deviation", "silent_slippage"]
_CRON_FIELDS = 5


class ConfigError(Exception):
    """Raised when the lead configuration is missing or invalid (the app refuses to start)."""


def _valid_email(value: str, field_name: str) -> str:
    value = value.strip().lower()
    if not _EMAIL_RE.match(value):
        raise ValueError(f"{field_name} must be a valid email address")
    return value


def validate_crontab(expr: str) -> str:
    """Validate a 5-field crontab expression for APScheduler.

    APScheduler numbers weekdays 0=Monday (unlike standard cron's 0=Sunday), so numeric
    day-of-week values silently shift by one day. We therefore require weekday *names*.
    """
    from apscheduler.triggers.cron import (
        CronTrigger,  # local import keeps config import light
    )

    fields = expr.split()
    if len(fields) != _CRON_FIELDS:
        raise ValueError(f"cron expression {expr!r} must have exactly 5 fields")
    if re.search(r"\d", fields[4]):
        raise ValueError(
            f"cron expression {expr!r}: use weekday names (e.g. 'mon-fri') in the day-of-week "
            "field; numeric weekdays are ambiguous between cron and APScheduler"
        )
    try:
        CronTrigger.from_crontab(expr, timezone=ZoneInfo("UTC"))
    except ValueError as exc:
        raise ValueError(f"invalid cron expression {expr!r}: {exc}") from exc
    return expr


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class LeadConfig(_StrictModel):
    display_name: str = "Delivery Lead"
    email: str
    timezone: str = "UTC"
    # How to read dates like 03/04/2026 in an uploaded target-date sheet when the file itself does not settle it
    # (no date in it has a day above 12). DMY = 3 April, MDY = 4 March.
    date_order: Literal["DMY", "MDY"] = "DMY"

    @field_validator("email")
    @classmethod
    def _email(cls, v: str) -> str:
        return _valid_email(v, "lead.email")

    @field_validator("timezone")
    @classmethod
    def _tz(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"lead.timezone {v!r} is not a valid IANA time zone") from exc
        return v


class RoleInferenceConfig(_StrictModel):
    """Maps ADO Activity values / Work Item Types to Dev or QA votes (case-insensitive)."""

    qa_activities: list[str] = Field(default_factory=lambda: ["Testing"])
    dev_activities: list[str] = Field(
        default_factory=lambda: ["Development", "Design", "Deployment", "Documentation", "Requirements"]
    )
    qa_work_item_types: list[str] = Field(default_factory=lambda: ["Test Case", "Test Plan", "Test Suite"])
    dev_work_item_types: list[str] = Field(
        default_factory=lambda: ["Task", "User Story", "Product Backlog Item", "Feature"]
    )


def _one_list_per_state(model: BaseModel, names: tuple[str, ...], key: str, hint: str) -> None:
    """Refuse an empty state name, or one state (case-insensitive) in two of ``names``."""
    seen: dict[str, str] = {}
    for name in names:
        for state in getattr(model, name):
            folded = state.strip().casefold()
            if not folded:
                raise ValueError(f"ado.{key}.{name} has an empty state name")
            if folded in seen and seen[folded] != name:
                raise ValueError(f"ado.{key}: state {state!r} is listed for both {seen[folded]} and {name}; {hint}")
            seen[folded] = name


STAGE_NAMES = ("dev", "qa_automation", "qa_signoff", "signed_off")


class StageStatesConfig(_StrictModel):
    """Which ADO states put an active work item in each delivery stage (case-insensitive).

    Stages run Dev, QA automation, QA sign-off, Signed off. A state in none of the lists is in Dev, so ``dev`` only
    documents the team's Dev states. Closed states never reach the engine (the sync skips ``closed_states``). The
    lead can change a state's stage on the dashboard; that is stored in SQLite and wins over this list.
    """

    dev: list[str] = Field(default_factory=list)
    qa_automation: list[str] = Field(default_factory=list)
    qa_signoff: list[str] = Field(default_factory=list)
    signed_off: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _one_stage_per_state(self) -> StageStatesConfig:
        _one_list_per_state(self, STAGE_NAMES, "stage_states", "list each state under one stage")
        return self

    @classmethod
    def from_milestones(cls, states: MilestoneStatesConfig) -> StageStatesConfig:
        """The older form: a state that shows a milestone is reached puts the item in the next stage."""
        return cls(qa_automation=list(states.dev_complete), qa_signoff=list(states.qa_automation),
                   signed_off=list(states.qa_signoff))


def _default_stage_states() -> StageStatesConfig:
    return StageStatesConfig(qa_automation=["Resolved"])


class MilestoneStatesConfig(_StrictModel):
    """The older form of ``ado.stage_states``: the ADO states that show each milestone is reached.

    A state listed under ``dev_complete`` puts an item in QA automation, under ``qa_automation`` in QA sign-off, and
    under ``qa_signoff`` in Signed off. Still read, so existing YAML keeps working; new YAML uses ``stage_states``.
    """

    dev_complete: list[str] = Field(default_factory=lambda: ["Resolved"])
    qa_automation: list[str] = Field(default_factory=list)
    qa_signoff: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _one_milestone_per_state(self) -> MilestoneStatesConfig:
        _one_list_per_state(self, ("dev_complete", "qa_automation", "qa_signoff"), "milestone_states",
                            "list each state once, under the last milestone it shows")
        return self


class AdoConfig(_StrictModel):
    organization: str = Field(min_length=1)
    project: str = Field(min_length=1)
    area_path: str = Field(min_length=1)
    include_sub_areas: bool = True
    exclude_emails: list[str] = Field(default_factory=list)
    closed_states: list[str] = Field(default_factory=lambda: ["Closed", "Done", "Removed"])
    work_item_types: list[str] = Field(default_factory=list)
    target_date_fields: list[str] = Field(
        default_factory=lambda: [
            "Microsoft.VSTS.Scheduling.TargetDate",
            "Microsoft.VSTS.Scheduling.DueDate",
            "Microsoft.VSTS.Scheduling.FinishDate",
        ],
        min_length=1,
    )
    role_inference: RoleInferenceConfig = Field(default_factory=RoleInferenceConfig)
    committed_states: list[str] = Field(default_factory=lambda: ["Active", "Committed", "In Progress", "Doing"])
    closing_states: list[str] = Field(default_factory=lambda: ["Resolved"])
    stage_states: StageStatesConfig = Field(default_factory=_default_stage_states)
    milestone_states: MilestoneStatesConfig | None = None  # the older form of stage_states, still read
    api_version: str = "7.1"
    base_url: str = "https://dev.azure.com"

    @field_validator("area_path")
    @classmethod
    def _normalize_area(cls, v: str) -> str:
        # ADO area paths use backslashes; accept forward slashes for YAML convenience.
        normalized = v.replace("/", "\\").strip("\\")
        if not normalized:
            raise ValueError("ado.area_path must not be empty")
        return normalized

    @field_validator("exclude_emails")
    @classmethod
    def _lower_excludes(cls, v: list[str]) -> list[str]:
        return [e.strip().lower() for e in v if e.strip()]

    @field_validator("base_url")
    @classmethod
    def _strip_base(cls, v: str) -> str:
        return v.rstrip("/")

    @model_validator(mode="after")
    def _stages_from_milestones(self) -> AdoConfig:
        if self.milestone_states is not None:
            if "stage_states" in self.model_fields_set:
                raise ValueError("ado.stage_states and ado.milestone_states are both set: keep stage_states only "
                                 "(milestone_states is its older form)")
            self.stage_states = StageStatesConfig.from_milestones(self.milestone_states)
        return self


class AzureOpenAIConfig(_StrictModel):
    deployment: str = Field(min_length=1)
    api_version: str = "2024-10-21"


class LLMConfig(_StrictModel):
    provider: LLMProvider = "ollama"
    model: str = Field("mistral-nemo", min_length=1)
    base_url: str | None = None
    allow_external_api: bool = False
    redact_emails: bool = True
    temperature: float = Field(0.0, ge=0.0, le=2.0)
    timeout_seconds: float = Field(120.0, gt=0)
    max_output_tokens: int = Field(1024, gt=0)
    azure: AzureOpenAIConfig | None = None

    @property
    def is_external(self) -> bool:
        return self.provider not in LOCAL_LLM_PROVIDERS

    @property
    def mode(self) -> Literal["local", "external"]:
        return "external" if self.is_external else "local"

    @model_validator(mode="after")
    def _external_call_guardrail(self) -> LLMConfig:
        if self.is_external and not self.allow_external_api:
            raise ValueError(
                f"llm.provider '{self.provider}' sends standup data to an external API. "
                "Refusing to start: set llm.allow_external_api: true to permit this explicitly, "
                "or use provider: 'ollama' for local inference."
            )
        if self.provider in ("openai_compatible", "azure_openai") and not self.base_url:
            raise ValueError(f"llm.base_url is required for provider '{self.provider}'")
        if self.provider == "azure_openai" and self.azure is None:
            raise ValueError("llm.azure.deployment is required for provider 'azure_openai'")
        return self


class CirclebackConfig(_StrictModel):
    enabled: bool = False
    mode: Literal["api_poll", "webhook"] = "api_poll"
    meeting_name_filter: str = "standup"
    lookback_days: int = Field(2, ge=1, le=30)
    fuzzy_match_threshold: float = Field(0.85, gt=0.0, le=1.0)


class ThresholdsConfig(_StrictModel):
    stall_days_limit: int = Field(3, ge=1)
    max_new_unplanned_items: int = Field(2, ge=1)
    wip_lookback_working_days: int = Field(5, ge=1)
    deadline_warning_days: int = Field(2, ge=0)
    focus_drift_ratio: float = Field(0.5, ge=0.0, le=1.0)
    silent_slippage_standups: int = Field(2, ge=2)
    cooldown_hours_per_member: float = Field(48.0, ge=1.0)
    holidays: list[date] = Field(default_factory=list)


class LeaveModeConfig(_StrictModel):
    enabled: bool = False
    start_date: date | None = None
    end_date: date | None = None
    auto_send_outlook: bool = False
    acting_backup_email: str | None = None

    @field_validator("acting_backup_email")
    @classmethod
    def _backup_email(cls, v: str | None) -> str | None:
        return None if v in (None, "") else _valid_email(v, "leave_mode.acting_backup_email")

    @model_validator(mode="after")
    def _consistency(self) -> LeaveModeConfig:
        if self.auto_send_outlook and not self.enabled:
            raise ValueError("leave_mode.auto_send_outlook requires leave_mode.enabled: true")
        if self.enabled:
            if self.start_date is None or self.end_date is None:
                raise ValueError("leave_mode.start_date and end_date are required when leave mode is enabled")
            if self.start_date > self.end_date:
                raise ValueError("leave_mode.start_date must be on or before end_date")
            if not self.acting_backup_email:
                raise ValueError("leave_mode.acting_backup_email is required when leave mode is enabled")
        return self

    def window_contains(self, day: date) -> bool:
        return (
            self.enabled
            and self.start_date is not None
            and self.end_date is not None
            and self.start_date <= day <= self.end_date
        )


class NotifierConfig(_StrictModel):
    """What turns into a member check-in, and how often. The subject prefix is NOT configurable."""

    alert_types: list[NotifiableAlertType] = Field(default_factory=lambda: list(NOTIFIABLE_ALERT_TYPES), min_length=1)
    min_severity: Literal["low", "medium", "high"] = "medium"
    max_items_per_message: int = Field(10, ge=1, le=50)
    draft_cooldown_hours: float = Field(24.0, ge=1.0)
    max_snapshot_age_days: int = Field(1, ge=0, le=7)  # older ADO data never produces member messages
    calibration_previews: bool = True  # calibration mode records dry-run previews (never emails members)
    reply_to_backup: bool = True  # replies go to leave_mode.acting_backup_email
    cc_lead: bool = False  # also CC lead.email on check-ins (the acting backup is always CC'd)
    include_work_item_links: bool = True

    @field_validator("alert_types")
    @classmethod
    def _unique_types(cls, v: list[str]) -> list[str]:
        return list(dict.fromkeys(v))


class LeadGovernanceConfig(_StrictModel):
    leave_mode: LeaveModeConfig = Field(default_factory=LeaveModeConfig)
    notifier: NotifierConfig = Field(default_factory=NotifierConfig)


class GraphConfig(_StrictModel):
    enabled: bool = False
    sender_mailbox: str | None = None
    authority: str = "https://login.microsoftonline.com"  # national clouds: e.g. login.microsoftonline.us
    base_url: str = "https://graph.microsoft.com/v1.0"  # national clouds: e.g. graph.microsoft.us/v1.0
    save_to_sent_items: bool = True

    @field_validator("sender_mailbox")
    @classmethod
    def _sender(cls, v: str | None) -> str | None:
        return None if v in (None, "") else _valid_email(v, "graph.sender_mailbox")

    @field_validator("authority", "base_url")
    @classmethod
    def _https(cls, v: str) -> str:
        if not v.startswith("https://"):
            raise ValueError("Microsoft Graph endpoints must use https://")
        return v.rstrip("/")


class ScheduleConfig(_StrictModel):
    """Cron times in lead.timezone. Set a job's cron to null to leave that job out of the schedule."""

    enabled: bool = False
    ado_sync_cron: str | None = "30 8 * * mon-fri"
    circleback_ingest_cron: str | None = "40 8 * * mon-fri"
    drift_eval_cron: str | None = "50 8 * * mon-fri"
    notifier_cron: str | None = "0 9 * * mon-fri"

    @field_validator("ado_sync_cron", "circleback_ingest_cron", "drift_eval_cron", "notifier_cron")
    @classmethod
    def _cron(cls, v: str | None) -> str | None:
        return None if v in (None, "") else validate_crontab(v)

    def jobs(self) -> dict[str, str]:
        """``job id → cron`` for every job with a cron (order = daily pipeline order)."""
        crons = {
            "ado_sync": self.ado_sync_cron,
            "circleback_ingest": self.circleback_ingest_cron,
            "drift_eval": self.drift_eval_cron,
            "notifier": self.notifier_cron,
        }
        return {job: cron for job, cron in crons.items() if cron}


class AppConfig(_StrictModel):
    lead: LeadConfig
    ado: AdoConfig
    llm: LLMConfig = Field(default_factory=LLMConfig)
    circleback: CirclebackConfig = Field(default_factory=CirclebackConfig)
    thresholds: ThresholdsConfig = Field(default_factory=ThresholdsConfig)
    lead_governance: LeadGovernanceConfig = Field(default_factory=LeadGovernanceConfig)
    graph: GraphConfig = Field(default_factory=GraphConfig)
    schedule: ScheduleConfig = Field(default_factory=ScheduleConfig)

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.lead.timezone)


def _format_validation_error(exc: ValidationError) -> str:
    lines = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err["loc"]) or "<root>"
        lines.append(f"  - {loc}: {err['msg']}")
    return "\n".join(lines)


def parse_config(data: dict[str, Any], source: str = "<dict>") -> AppConfig:
    try:
        return AppConfig.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(f"Invalid configuration in {source}:\n{_format_validation_error(exc)}") from exc


def load_config(path: str | Path) -> AppConfig:
    """Load and validate ``lead-config.yaml``; raises ``ConfigError`` (fail closed)."""
    p = Path(path)
    if not p.is_file():
        raise ConfigError(f"Config file not found: {p}")
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"Config file {p} is not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"Config file {p} must contain a YAML mapping at the top level")
    return parse_config(data, source=str(p))


class Secrets(BaseSettings):
    """Secrets and endpoints from the environment / ``.env``. Never put these in YAML."""

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", case_sensitive=False
    )

    ado_pat: SecretStr | None = None
    circleback_api_key: SecretStr | None = None
    circleback_webhook_secret: SecretStr | None = None
    llm_api_key: SecretStr | None = None
    openai_api_key: SecretStr | None = None
    azure_openai_api_key: SecretStr | None = None
    gemini_api_key: SecretStr | None = None
    anthropic_api_key: SecretStr | None = None
    ollama_base_url: str | None = DEFAULT_OLLAMA_BASE_URL  # always a str after validation
    graph_tenant_id: str | None = None
    graph_client_id: str | None = None
    graph_client_secret: SecretStr | None = None
    graph_access_token: SecretStr | None = None

    @field_validator("*", mode="before")
    @classmethod
    def _blank_is_unset(cls, v: Any) -> Any:
        # ``.env.example`` copies leave keys blank (``ADO_PAT=``): treat those as unset. Also trim
        # stray whitespace / ``\r`` (Windows CRLF ``.env`` files) that would corrupt auth headers.
        if isinstance(v, str):
            v = v.strip()
            return v or None
        return v

    @field_validator("ollama_base_url", mode="after")
    @classmethod
    def _ollama_default(cls, v: str | None) -> str:
        return (v or DEFAULT_OLLAMA_BASE_URL).rstrip("/")

    def llm_api_key_for(self, provider: str) -> SecretStr | None:
        """``LLM_API_KEY`` first, then the provider-specific variable; Ollama needs none."""
        if provider in LOCAL_LLM_PROVIDERS:
            return None
        if self.llm_api_key is not None:
            return self.llm_api_key
        env_name = PROVIDER_KEY_ENV.get(provider)
        return getattr(self, env_name.lower()) if env_name else None


class RuntimeSettings(BaseSettings):
    """Process-level settings (paths, logging) from the environment."""

    model_config = SettingsConfigDict(extra="ignore", case_sensitive=False)

    config_path: str = DEFAULT_CONFIG_PATH
    db_path: str = DEFAULT_DB_PATH
    log_level: str = "INFO"


def configure_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
