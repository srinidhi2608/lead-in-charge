"""FastAPI application: health, ADO sync API, and the server-rendered dashboard.

Startup is fail-closed: an invalid ``lead-config.yaml`` (e.g. an online LLM provider without
``llm.allow_external_api: true``) raises during lifespan and the server refuses to start.
Run with a single uvicorn worker (APScheduler runs in-process from Phase 4).
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

from app import __version__, db
from app.clients.ado_client import AdoConfigurationError, AdoError
from app.clients.tls import default_ssl_context, extra_ca_location, find_extra_ca_files
from app.config import AppConfig, RuntimeSettings, Secrets, configure_logging, load_config
from app.services.sync_service import SyncAlreadyRunning, run_ado_sync

logger = logging.getLogger(__name__)

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


@dataclass(frozen=True)
class AppContext:
    config: AppConfig
    secrets: Secrets
    db_path: str


def _ctx(request: Request) -> AppContext:
    return request.app.state.ctx


def governance_mode(cfg: AppConfig, today: Any) -> dict[str, Any]:
    """Human-readable notifier mode (display only; enforcement lives in the notifier, Phase 4)."""
    leave = cfg.lead_governance.leave_mode
    if not leave.enabled:
        return {"key": "calibration", "label": "Calibration (lead digest only)"}
    in_window = leave.window_contains(today)
    if leave.auto_send_outlook and in_window:
        label = "Leave window ACTIVE: transparent auto-send enabled"
        key = "leave_send"
    elif in_window:
        label = "Leave window active: Outlook drafts only"
        key = "leave_draft"
    else:
        label = f"Leave mode configured ({leave.start_date} → {leave.end_date}), outside window: drafts only"
        key = "leave_draft"
    return {"key": key, "label": label, "backup": leave.acting_backup_email}


def llm_status(cfg: AppConfig) -> dict[str, Any]:
    return {
        "provider": cfg.llm.provider,
        "model": cfg.llm.model,
        "mode": cfg.llm.mode,
        "allow_external_api": cfg.llm.allow_external_api,
        "redact_emails": cfg.llm.redact_emails,
    }


def create_app(
    *,
    config: AppConfig | None = None,
    secrets: Secrets | None = None,
    db_path: str | None = None,
) -> FastAPI:
    """App factory. Tests inject config/secrets/db_path; production reads env + YAML."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        runtime = RuntimeSettings()
        configure_logging(runtime.log_level)
        cfg = config or load_config(runtime.config_path)  # ConfigError → refuse to start
        path = db_path or runtime.db_path
        default_ssl_context()  # fail fast on an unreadable CA file in ./certs (TLSConfigError)
        version = db.init_db(path)
        app.state.ctx = AppContext(config=cfg, secrets=secrets or Secrets(), db_path=path)
        logger.info(
            "Delivery Governance Engine %s started: area=%r llm=%s/%s (%s) schema=v%d",
            __version__, cfg.ado.area_path, cfg.llm.provider, cfg.llm.model, cfg.llm.mode, version,
        )
        yield

    app = FastAPI(title="Delivery Governance Engine", version=__version__, lifespan=lifespan)

    @app.get("/health")
    def health(request: Request) -> JSONResponse:
        ctx = _ctx(request)
        try:
            schema = db.ping(ctx.db_path)
            db_status = "ok"
        except Exception as exc:  # noqa: BLE001 (report, don't crash the probe)
            logger.error("Health check DB failure: %s", exc)
            schema, db_status = None, "error"
        body = {
            "status": "ok" if db_status == "ok" else "degraded",
            "version": __version__,
            "db": db_status,
            "schema_version": schema,
            "config_loaded": True,
            "llm": {"provider": ctx.config.llm.provider, "model": ctx.config.llm.model, "mode": ctx.config.llm.mode},
            "tls": {"extra_ca_files": len(find_extra_ca_files(extra_ca_location()))},
        }
        return JSONResponse(body, status_code=200 if db_status == "ok" else 503)

    @app.post("/api/sync/ado")
    def sync_ado(request: Request) -> dict[str, Any]:
        ctx = _ctx(request)
        try:
            summary = run_ado_sync(ctx.config, ctx.secrets, ctx.db_path)
        except SyncAlreadyRunning as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except AdoConfigurationError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except AdoError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return summary.to_dict()

    @app.get("/api/roster/latest")
    def roster_latest(request: Request) -> dict[str, Any]:
        ctx = _ctx(request)
        with db.session(ctx.db_path) as conn:
            snapshot_date = db.latest_snapshot_date(conn)
            members = db.list_roster(conn, snapshot_date) if snapshot_date else []
            teams = db.list_teams(conn, snapshot_date) if snapshot_date else []
        return {"snapshot_date": snapshot_date, "teams": teams, "members": members}

    @app.get("/api/work-items/latest")
    def work_items_latest(request: Request) -> dict[str, Any]:
        ctx = _ctx(request)
        with db.session(ctx.db_path) as conn:
            snapshot_date = db.latest_snapshot_date(conn)
            items = db.list_work_items(conn, snapshot_date) if snapshot_date else []
        return {
            "snapshot_date": snapshot_date,
            "count": len(items),
            "missing_target_date_count": sum(1 for i in items if not i["target_date"]),
            "items": items,
        }

    @app.get("/api/sync/runs")
    def sync_runs(request: Request, limit: int = 20) -> dict[str, Any]:
        ctx = _ctx(request)
        with db.session(ctx.db_path) as conn:
            return {"runs": db.recent_runs(conn, limit=max(1, min(limit, 200)))}

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request) -> HTMLResponse:
        ctx = _ctx(request)
        cfg = ctx.config
        with db.session(ctx.db_path) as conn:
            snapshot_date = db.latest_snapshot_date(conn)
            teams = db.list_teams(conn, snapshot_date) if snapshot_date else []
            roster = db.list_roster(conn, snapshot_date) if snapshot_date else []
            items = db.list_work_items(conn, snapshot_date) if snapshot_date else []
            runs = db.recent_runs(conn, run_type="ado_sync", limit=5)
        today = datetime.now(UTC).astimezone(cfg.tz).date()
        context = {
            "version": __version__,
            "cfg": cfg,
            "llm": llm_status(cfg),
            "mode": governance_mode(cfg, today),
            "today": today.isoformat(),
            "snapshot_date": snapshot_date,
            "teams": teams,
            "roster": roster,
            "items": items,
            "missing_count": sum(1 for i in items if not i["target_date"]),
            "unassigned_count": sum(1 for i in items if not i["assigned_to_email"]),
            "last_run": runs[0] if runs else None,
            "workitem_url": (
                f"{cfg.ado.base_url}/{quote(cfg.ado.organization, safe='')}/"
                f"{quote(cfg.ado.project, safe='')}/_workitems/edit/"
            ),
        }
        return TEMPLATES.TemplateResponse(request, "dashboard.html", context)

    return app


app = create_app()
