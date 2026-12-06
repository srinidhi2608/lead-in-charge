"""FastAPI application: health, ADO sync, drift evaluation, digest APIs and the dashboard.

Startup is fail-closed: an invalid ``lead-config.yaml`` (e.g. an online LLM provider without
``llm.allow_external_api: true``) raises during lifespan and the server refuses to start.
Run with a single uvicorn worker (APScheduler runs in-process from Phase 4).
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.templating import Jinja2Templates

from app import __version__, db
from app.clients.ado_client import AdoConfigurationError, AdoError
from app.clients.tls import default_ssl_context, extra_ca_location, find_extra_ca_files
from app.config import AppConfig, RuntimeSettings, Secrets, configure_logging, load_config
from app.services import dashboard
from app.services.delta_engine import RUN_TYPE as DRIFT_RUN_TYPE
from app.services.delta_engine import NoSnapshotError, evaluate_drift, workitem_base_url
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
    def work_items_latest(
        request: Request,
        state: str | None = None,
        type: str | None = None,  # noqa: A002 (public query parameter name)
        assignee: str | None = Query(None, description="Email, or 'unassigned'"),
        horizon: str | None = Query(None, description="overdue|due_soon|next_2_weeks|later|missing"),
        alert: str | None = Query(None, description="any|none|stall|deadline_risk"),
        q: str | None = Query(None, description="Text search over id, title and assignee"),
        sort: dashboard.SortKey | None = None,
        order: Literal["asc", "desc"] = "asc",
    ) -> dict[str, Any]:
        ctx = _ctx(request)
        with db.session(ctx.db_path) as conn:
            snapshot_date = db.latest_snapshot_date(conn)
            view = dashboard.build_view(conn, ctx.config, snapshot_date) if snapshot_date else None
        rows = view["items"] if view else []
        selected = dashboard.filter_items(
            rows, state=state, work_item_type=type, assignee=assignee, horizon=horizon, alert=alert, q=q
        )
        if sort:
            selected = dashboard.sort_items(selected, sort, descending=order == "desc")
        hidden = ("alerts", "assignee_key", "search")
        return {
            "snapshot_date": snapshot_date,
            "total": len(rows),
            "count": len(selected),
            "missing_target_date_count": sum(1 for i in rows if not i["target_date"]),
            "items": [{k: v for k, v in r.items() if k not in hidden} for r in selected],
        }

    @app.get("/api/sync/runs")
    def sync_runs(request: Request, limit: int = 20) -> dict[str, Any]:
        ctx = _ctx(request)
        with db.session(ctx.db_path) as conn:
            return {"runs": db.recent_runs(conn, limit=max(1, min(limit, 200)))}

    @app.post("/api/drift/evaluate")
    def drift_evaluate(request: Request, snapshot_date: date | None = None) -> dict[str, Any]:
        ctx = _ctx(request)
        try:
            summary = evaluate_drift(
                ctx.config, ctx.db_path, snapshot_date=snapshot_date.isoformat() if snapshot_date else None
            )
        except NoSnapshotError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return summary.to_dict()

    @app.get("/api/drift/alerts/latest")
    def drift_alerts_latest(request: Request) -> dict[str, Any]:
        ctx = _ctx(request)
        with db.session(ctx.db_path) as conn:
            snapshot_date = db.latest_snapshot_date(conn)
            alerts = db.list_drift_alerts(conn, snapshot_date) if snapshot_date else []
            run = db.latest_run(conn, DRIFT_RUN_TYPE, snapshot_date=snapshot_date) if snapshot_date else None
            evaluated = run is not None
        return {"snapshot_date": snapshot_date, "evaluated": evaluated, "count": len(alerts), "alerts": alerts}

    @app.get("/api/digest/latest")
    def digest_latest(request: Request, format: Literal["json", "md", "html"] = "json") -> Any:  # noqa: A002
        ctx = _ctx(request)
        with db.session(ctx.db_path) as conn:
            digest = db.get_digest(conn)
        if digest is None:
            raise HTTPException(status_code=404, detail="No digest yet: run POST /api/drift/evaluate first.")
        if format == "md":
            return PlainTextResponse(digest["markdown"], media_type="text/markdown; charset=utf-8")
        if format == "html":
            return HTMLResponse(digest["html"])
        return digest["payload"]

    @app.get("/", response_class=HTMLResponse)
    def dashboard_page(request: Request) -> HTMLResponse:
        ctx = _ctx(request)
        cfg = ctx.config
        with db.session(ctx.db_path) as conn:
            snapshot_date = db.latest_snapshot_date(conn)
            teams = db.list_teams(conn, snapshot_date) if snapshot_date else []
            view = dashboard.build_view(conn, cfg, snapshot_date) if snapshot_date else None
            runs = db.recent_runs(conn, run_type="ado_sync", limit=1)
            has_digest = db.get_digest(conn) is not None
        today = datetime.now(UTC).astimezone(cfg.tz).date()
        context = {
            "version": __version__,
            "cfg": cfg,
            "llm": llm_status(cfg),
            "mode": governance_mode(cfg, today),
            "today": today.isoformat(),
            "snapshot_date": snapshot_date,
            "teams": teams,
            "view": view,
            "has_digest": has_digest,
            "last_run": runs[0] if runs else None,
            "workitem_url": workitem_base_url(cfg),
        }
        return TEMPLATES.TemplateResponse(request, "dashboard.html", context)

    return app


app = create_app()
