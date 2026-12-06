"""Phase 0: config validation guardrails, DB migrations, /health, and Docker/compose invariants."""

from __future__ import annotations

import copy
import re
import sqlite3
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from app import db
from app.config import ConfigError, Secrets, load_config, parse_config, validate_crontab
from app.main import create_app

from .conftest import REPO_ROOT

EXTERNAL_PROVIDERS = ["openai", "azure_openai", "gemini", "anthropic", "openai_compatible"]


def _with(base: dict[str, Any], **sections: dict[str, Any]) -> dict[str, Any]:
    data = copy.deepcopy(base)
    for key, value in sections.items():
        data[key] = value
    return data


# --------------------------------------------------------------------------- config


def test_example_config_loads_with_local_ollama_default() -> None:
    cfg = load_config(REPO_ROOT / "config" / "lead-config.yaml")
    assert cfg.llm.provider == "ollama"
    assert cfg.llm.model == "mistral-nemo"
    assert cfg.llm.allow_external_api is False
    assert cfg.llm.mode == "local"
    assert cfg.lead_governance.leave_mode.enabled is False
    assert cfg.lead_governance.leave_mode.auto_send_outlook is False
    assert cfg.graph.enabled is False
    assert cfg.schedule.enabled is False


@pytest.mark.parametrize("provider", EXTERNAL_PROVIDERS)
def test_external_provider_refused_without_allow_external_api(config_dict: dict, provider: str) -> None:
    llm = {"provider": provider, "model": "m", "base_url": "https://llm.example.com",
           "azure": {"deployment": "d"} if provider == "azure_openai" else None}
    with pytest.raises(ConfigError, match="allow_external_api"):
        parse_config(_with(config_dict, llm=llm))
    with pytest.raises(ConfigError, match="allow_external_api"):  # explicit false is refused too
        parse_config(_with(config_dict, llm={**llm, "allow_external_api": False}))


@pytest.mark.parametrize("provider", ["openai", "gemini", "anthropic"])
def test_external_provider_allowed_when_explicitly_enabled(config_dict: dict, provider: str) -> None:
    cfg = parse_config(_with(config_dict, llm={"provider": provider, "model": "m", "allow_external_api": True}))
    assert cfg.llm.is_external and cfg.llm.mode == "external"
    assert cfg.llm.redact_emails is True  # redaction defaults on


def test_provider_specific_requirements(config_dict: dict) -> None:
    with pytest.raises(ConfigError, match="base_url"):
        parse_config(_with(config_dict, llm={"provider": "openai_compatible", "model": "m",
                                             "allow_external_api": True}))
    with pytest.raises(ConfigError, match="deployment"):
        parse_config(_with(config_dict, llm={"provider": "azure_openai", "model": "m", "allow_external_api": True,
                                             "base_url": "https://x.openai.azure.com"}))
    cfg = parse_config(_with(config_dict, llm={"provider": "azure_openai", "model": "m", "allow_external_api": True,
                                               "base_url": "https://x.openai.azure.com",
                                               "azure": {"deployment": "gpt"}}))
    assert cfg.llm.azure is not None and cfg.llm.azure.deployment == "gpt"


def test_unknown_keys_rejected_so_no_static_roster_can_be_configured(config_dict: dict) -> None:
    with pytest.raises(ConfigError, match="team_members"):
        parse_config(_with(config_dict, team_members=[{"name": "Someone", "email": "someone@example.com"}]))
    bad_ado = {**config_dict["ado"], "developers": ["someone@example.com"]}
    with pytest.raises(ConfigError, match="developers"):
        parse_config(_with(config_dict, ado=bad_ado))


@pytest.mark.parametrize(
    ("leave", "message"),
    [
        ({"enabled": True, "acting_backup_email": "backup@example.com"}, "start_date and end_date"),
        ({"enabled": True, "start_date": "2027-01-10", "end_date": "2027-01-05",
          "acting_backup_email": "backup@example.com"}, "on or before"),
        ({"enabled": True, "start_date": "2027-01-04", "end_date": "2027-01-15"}, "acting_backup_email"),
        ({"enabled": False, "auto_send_outlook": True}, "requires leave_mode.enabled"),
        ({"enabled": True, "start_date": "2027-01-04", "end_date": "2027-01-15",
          "acting_backup_email": "not-an-email"}, "valid email"),
    ],
)
def test_leave_mode_validation(config_dict: dict, leave: dict, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        parse_config(_with(config_dict, lead_governance={"leave_mode": leave}))


def test_leave_window_inclusive(config_dict: dict) -> None:
    cfg = parse_config(_with(config_dict, lead_governance={"leave_mode": {
        "enabled": True, "start_date": "2027-01-04", "end_date": "2027-01-15",
        "acting_backup_email": "Backup@Example.com"}}))
    leave = cfg.lead_governance.leave_mode
    assert leave.acting_backup_email == "backup@example.com"
    assert leave.window_contains(date(2027, 1, 4)) and leave.window_contains(date(2027, 1, 15))
    assert not leave.window_contains(date(2027, 1, 3)) and not leave.window_contains(date(2027, 1, 16))


def test_timezone_and_cron_validation(config_dict: dict) -> None:
    with pytest.raises(ConfigError, match="IANA"):
        parse_config(_with(config_dict, lead={**config_dict["lead"], "timezone": "Mars/Olympus"}))
    with pytest.raises(ValueError, match="weekday names"):
        validate_crontab("30 8 * * 1-5")  # APScheduler would run this Tue–Sat
    with pytest.raises(ValueError, match="5 fields"):
        validate_crontab("30 8 * *")
    with pytest.raises(ValueError, match="invalid cron"):
        validate_crontab("99 8 * * mon-fri")
    assert validate_crontab("0 9 * * mon-fri") == "0 9 * * mon-fri"


def test_ado_normalization(config_dict: dict) -> None:
    ado = {**config_dict["ado"], "area_path": "Payments Platform/Checkout/", "exclude_emails": [" Bot@Example.com "]}
    cfg = parse_config(_with(config_dict, ado=ado))
    assert cfg.ado.area_path == "Payments Platform\\Checkout"
    assert cfg.ado.exclude_emails == ["bot@example.com"]


def test_secrets_blank_values_and_llm_key_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ADO_PAT", "   ")
    monkeypatch.setenv("OLLAMA_BASE_URL", "")
    monkeypatch.setenv("GEMINI_API_KEY", "gem-key")
    s = Secrets(_env_file=None)
    assert s.ado_pat is None
    assert s.ollama_base_url == "http://host.docker.internal:11434"
    assert s.llm_api_key_for("ollama") is None
    assert s.llm_api_key_for("gemini").get_secret_value() == "gem-key"
    assert s.llm_api_key_for("anthropic") is None
    monkeypatch.setenv("LLM_API_KEY", "generic-key")
    s = Secrets(_env_file=None)
    assert s.llm_api_key_for("gemini").get_secret_value() == "generic-key"
    assert "generic-key" not in repr(s)  # SecretStr never leaks via repr


# --------------------------------------------------------------------------- database


def test_init_db_is_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "pulse.db"
    assert db.init_db(path) == db.LATEST_SCHEMA_VERSION
    assert db.init_db(path) == db.LATEST_SCHEMA_VERSION
    with db.session(path) as conn:
        assert db.schema_version(conn) == db.LATEST_SCHEMA_VERSION
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"sync_runs", "team_snapshots", "roster_snapshots", "work_item_snapshots"} <= tables


def test_init_db_refuses_newer_schema(tmp_path: Path) -> None:
    path = tmp_path / "pulse.db"
    db.init_db(path)
    with db.session(path) as conn:
        conn.execute(f"PRAGMA user_version = {db.LATEST_SCHEMA_VERSION + 5}")
    with pytest.raises(db.DatabaseError, match="newer"):
        db.init_db(path)


def test_snapshot_replace_requires_transaction(db_path: Path) -> None:
    with db.session(db_path) as conn, pytest.raises(RuntimeError, match="transaction"):
        db.replace_ado_snapshot(conn, "2026-12-07", teams=[], roster=[], work_items=[], captured_at="x")


def test_roster_role_constraint(db_path: Path) -> None:
    with db.session(db_path) as conn, pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO roster_snapshots VALUES ('2026-12-07', 'a@example.com', 'A', 'Boss', 'team', '[]', 0, 'x')"
        )


# --------------------------------------------------------------------------- app


def test_health_reports_status_without_secrets(app_config, db_path: Path) -> None:
    secrets = Secrets(_env_file=None, ado_pat="SENTINEL-PAT-123", llm_api_key="SENTINEL-LLM-456")
    with TestClient(create_app(config=app_config, secrets=secrets, db_path=str(db_path))) as client:
        res = client.get("/health")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "ok" and body["db"] == "ok" and body["config_loaded"] is True
    assert body["schema_version"] == db.LATEST_SCHEMA_VERSION
    assert body["llm"] == {"provider": "ollama", "model": "mistral-nemo", "mode": "local"}
    assert "SENTINEL" not in res.text


def test_dashboard_renders_before_first_sync(app_config, secrets, db_path: Path) -> None:
    with TestClient(create_app(config=app_config, secrets=secrets, db_path=str(db_path))) as client:
        res = client.get("/")
    assert res.status_code == 200
    assert "No ADO snapshot yet" in res.text
    assert "ollama" in res.text and "Local" in res.text
    assert "Calibration" in res.text
    assert "test-pat" not in res.text


def test_app_refuses_to_start_with_unsafe_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                 config_dict: dict) -> None:
    bad = _with(config_dict, llm={"provider": "openai", "model": "m"})
    cfg_path = tmp_path / "bad.yaml"
    cfg_path.write_text(yaml.safe_dump(bad), encoding="utf-8")
    monkeypatch.setenv("CONFIG_PATH", str(cfg_path))
    monkeypatch.setenv("DB_PATH", str(tmp_path / "pulse.db"))
    with pytest.raises(ConfigError, match="allow_external_api"), TestClient(create_app()):
        pass


# --------------------------------------------------------------------------- docker & repo invariants

# These inspect repo files that .dockerignore keeps out of the image (e.g. in `--target test`).
requires_repo_files = pytest.mark.skipif(
    not (REPO_ROOT / "docker-compose.yml").is_file(), reason="repository deployment files not present"
)


@requires_repo_files
def test_compose_contract() -> None:
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    svc = compose["services"]["governance-agent"]
    assert "./config/lead-config.yaml:/app/config/lead-config.yaml:ro" in svc["volumes"]
    assert "./data:/app/data" in svc["volumes"]
    assert "./certs:/app/certs:ro" in svc["volumes"]  # corporate root CAs, read-only
    assert "host.docker.internal:host-gateway" in svc["extra_hosts"]
    assert all(str(p).startswith("127.0.0.1:") for p in svc["ports"])
    assert svc["env_file"][0]["path"] == ".env"
    env = svc.get("environment", {})
    secret_like = re.compile(r"(^|_)(PAT|API_KEY|SECRET|TOKEN)($|_)")
    assert not any(secret_like.search(k) for k in env), "secrets must come from .env only"
    assert compose["services"]["ollama"]["profiles"] == ["bundled-ollama"]


@requires_repo_files
def test_dockerfile_runs_as_non_root_and_bakes_no_secrets() -> None:
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM python:${PYTHON_VERSION}-slim" in dockerfile and "ARG PYTHON_VERSION=3.12" in dockerfile
    runtime = dockerfile.split("AS runtime", 1)[1]
    assert "USER app" in runtime
    assert "--workers\", \"1\"" in runtime
    assert not re.search(r"^\s*(COPY|ADD)\s+.*\.env\b", dockerfile, re.MULTILINE)
    dockerignore = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").split()
    assert ".env" in dockerignore and "data" in dockerignore


@requires_repo_files
def test_env_example_lists_required_keys_without_values() -> None:
    env = {}
    for line in (REPO_ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            key, _, value = line.partition("=")
            env[key.strip()] = value.strip()
    for key in ("ADO_PAT", "CIRCLEBACK_API_KEY", "CIRCLEBACK_WEBHOOK_SECRET", "LLM_API_KEY", "OPENAI_API_KEY",
                "AZURE_OPENAI_API_KEY", "GEMINI_API_KEY", "ANTHROPIC_API_KEY", "GRAPH_CLIENT_SECRET"):
        assert key in env and env[key] == "", f"{key} must be present and blank"
    assert env["OLLAMA_BASE_URL"] == "http://host.docker.internal:11434"
    gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").split()
    assert ".env" in gitignore and "data/*" in gitignore


def test_no_hardcoded_people_in_code_or_config() -> None:
    """Zero static roster: only @example.com placeholders may appear in shipped code/config/templates."""
    email_re = re.compile(r"[A-Za-z0-9._%+*-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
    files = [*(REPO_ROOT / "app").rglob("*.py"), *(REPO_ROOT / "app").rglob("*.html"),
             REPO_ROOT / "config" / "lead-config.yaml"]
    offenders = [
        f"{path.relative_to(REPO_ROOT)}: {match}"
        for path in files
        for match in email_re.findall(path.read_text(encoding="utf-8"))
        if not match.lower().endswith("@example.com")
    ]
    assert offenders == []
