"""FastAPI application: health, ADO sync, drift, digest, Circleback, the notifier, the scheduler and the dashboard.

Startup is fail-closed: an invalid ``lead-config.yaml`` (e.g. an online LLM provider without
``llm.allow_external_api: true``) raises during lifespan and the server refuses to start.
Run with a single uvicorn worker: the APScheduler ``BackgroundScheduler`` runs in-process.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, unquote, urlsplit

from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict, Field

from app import __version__, db
from app.clients.ado_client import AdoConfigurationError, AdoError
from app.clients.circleback_client import (
    MAX_WEBHOOK_BODY_BYTES,
    SIGNATURE_HEADER,
    CirclebackConfigurationError,
    CirclebackError,
    CirclebackPayloadError,
    verify_signature,
)
from app.clients.graph_client import GraphConfigurationError, GraphError, graph_status
from app.clients.llm_client import ExternalLLMNotAllowedError, LLMConfigurationError
from app.clients.tls import default_ssl_context, extra_ca_location, find_extra_ca_files
from app.config import AppConfig, RuntimeSettings, Secrets, configure_logging, load_config
from app.services import dashboard
from app.services import reconciler as rc
from app.services import target_dates as td
from app.services import team_settings as ts
from app.services import weekly_report as wr
from app.services.delta_engine import RUN_TYPE as DRIFT_RUN_TYPE
from app.services.delta_engine import NoSnapshotError, evaluate_drift, workitem_base_url
from app.services.notifier import (
    NotEvaluatedError,
    NotifierAlreadyRunning,
    governance_mode,
    run_notifier,
)
from app.services.scheduler import build_scheduler, describe_schedule
from app.services.standup_ingest import (
    CirclebackDisabledError,
    IngestAlreadyRunning,
    run_circleback_ingest,
    store_payloads,
)
from app.services.sync_service import SyncAlreadyRunning, run_ado_sync

logger = logging.getLogger(__name__)

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


@dataclass
class AppContext:
    config: AppConfig
    secrets: Secrets
    db_path: str
    scheduler: Any = None  # BackgroundScheduler when schedule.enabled


def _ctx(request: Request) -> AppContext:
    return request.app.state.ctx


SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
WEBHOOK_PREFIX = "/api/webhooks/"


def is_cross_site(request: Request) -> bool:
    """True for a browser request sent by another site (a page the lead has open elsewhere).

    Browsers mark these with ``Sec-Fetch-Site: cross-site`` and an ``Origin`` naming the other
    site. curl, the CLI and server-to-server callers send neither, so they are unaffected.
    """
    if request.headers.get("sec-fetch-site") == "cross-site":
        return True
    origin = request.headers.get("origin")
    if origin is None:
        return False
    hosts = {h.strip().lower() for h in (request.headers.get("host"), request.headers.get("x-forwarded-host")) if h}
    return urlsplit(origin).netloc.lower() not in hosts


def _today(cfg: AppConfig) -> date:
    return datetime.now(UTC).astimezone(cfg.tz).date()


def governance_status(ctx: AppContext) -> dict[str, Any]:
    """Mode, the three send locks, Outlook readiness and the schedule (never secrets)."""
    cfg = ctx.config
    opts = cfg.lead_governance.notifier
    return {
        "mode": governance_mode(cfg, _today(cfg)).to_dict(),
        "graph": graph_status(cfg, ctx.secrets),
        "schedule": describe_schedule(cfg, ctx.scheduler),
        "notifier": {
            **opts.model_dump(),
            "cooldown_hours_per_member": cfg.thresholds.cooldown_hours_per_member,
        },
    }


def llm_status(cfg: AppConfig) -> dict[str, Any]:
    return {
        "provider": cfg.llm.provider,
        "model": cfg.llm.model,
        "mode": cfg.llm.mode,
        "allow_external_api": cfg.llm.allow_external_api,
        "redact_emails": cfg.llm.redact_emails,
    }


class MemberStatusChange(BaseModel):
    """``{"changes": {"email": true | false}}``: true marks the member active, false inactive."""

    model_config = ConfigDict(extra="forbid")
    changes: dict[str, bool] = Field(min_length=1, max_length=500)


class StageChange(BaseModel):
    """``{"stages": {"ADO state": "dev" | "qa_automation" | "qa_signoff" | "signed_off"}}``."""

    model_config = ConfigDict(extra="forbid")
    stages: dict[str, str] = Field(min_length=1, max_length=500)


def refresh_drift(ctx: AppContext, what: str) -> dict[str, Any]:
    """Evaluate the latest snapshot again after a settings change, so stored alerts and the digest follow it."""
    try:
        drift = evaluate_drift(ctx.config, ctx.db_path)
    except NoSnapshotError:
        return {"drift": None}
    except Exception as exc:  # the change is saved either way; say why the alerts were not refreshed
        logger.exception("Drift evaluation after a %s change failed", what)
        return {"drift_error": f"Saved, but drift evaluation failed: {exc}"}
    return {"drift": {"snapshot_date": drift.snapshot_date, "alerts": drift.alert_count}}


MAILTO_LIMIT = 1900  # keep mailto: links short enough for every mail client


def weekly_mailto(report: dict[str, Any], text: str) -> tuple[str, bool]:
    """A ``mailto:`` link that opens the lead's own mail client (nothing is sent by the engine).

    Returns ``(href, body_included)``; a summary too long for a link leaves a placeholder to paste into.
    """
    subject = f"Weekly summary to check: week of {report['week']['label']}"
    intro = (f"Weekly summary for the week of {report['week']['label']}, generated from Azure DevOps and standup "
             "notes. Please check it, correct anything missing or wrong, and use it for the activity tracker.\n\n")
    base = f"mailto:{quote(report['member']['email'], safe='@')}?subject={quote(subject)}&body="

    def body(value: str) -> str:
        return quote(value.replace("\n", "\r\n"))  # RFC 6068: line breaks are CRLF

    href = base + body(intro + text)
    if len(href) <= MAILTO_LIMIT:
        return href, True
    return base + body(intro + "[Paste the summary here]\n"), False


def _reconcile_in_background(ctx: AppContext, meeting_id: str) -> None:
    """Webhook follow-up: reconcile the stored meeting without holding the HTTP request open."""
    try:
        run_circleback_ingest(ctx.config, ctx.secrets, ctx.db_path, meeting_ids=[meeting_id], wait=True)
    except Exception:  # noqa: BLE001 (recorded in sync_runs; the meeting stays pending for the next run)
        logger.exception("Background reconciliation of Circleback meeting %s failed", meeting_id)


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
        recheck = rc.recheck_stored_standups(cfg, path)  # no LLM: only the rows stored before the mention check
        if recheck.rows:
            logger.info("Standup extractions re-checked: %d; %d work item(s) the meetings never referred to were "
                        "left out of %d of them", recheck.rows, recheck.items_left_out, recheck.rows_trimmed)
        ctx = AppContext(config=cfg, secrets=secrets or Secrets(), db_path=path)
        ctx.scheduler = build_scheduler(cfg, ctx.secrets, path)
        app.state.ctx = ctx
        mode = governance_mode(cfg, _today(cfg))
        logger.info(
            "Delivery Governance Engine %s started: area=%r llm=%s/%s (%s) schema=v%d mode=%s scheduler=%s",
            __version__, cfg.ado.area_path, cfg.llm.provider, cfg.llm.model, cfg.llm.mode, version, mode.key,
            "on" if ctx.scheduler else "off",
        )
        if ctx.scheduler is not None:
            ctx.scheduler.start()
            for job in ctx.scheduler.get_jobs():
                logger.info("Scheduled %s (%s): next run %s", job.id, job.name, job.next_run_time)
        try:
            yield
        finally:
            if ctx.scheduler is not None and ctx.scheduler.running:
                ctx.scheduler.shutdown(wait=False)

    app = FastAPI(title="Delivery Governance Engine", version=__version__, lifespan=lifespan)

    @app.middleware("http")
    async def refuse_cross_site_actions(request: Request, call_next: Any) -> Any:
        # The trigger routes (sync, ingest, evaluate, notify) change state and can send mail when every
        # lock holds, so a page on another site must not be able to fire them through the lead's browser.
        if (request.method not in SAFE_METHODS and not request.url.path.startswith(WEBHOOK_PREFIX)
                and is_cross_site(request)):
            return JSONResponse({"detail": "Cross-site request refused"}, status_code=403)
        return await call_next(request)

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
            "governance_mode": governance_mode(ctx.config, _today(ctx.config)).key,
            "scheduler": {"enabled": ctx.config.schedule.enabled,
                          "running": bool(ctx.scheduler and ctx.scheduler.running)},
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
            inactive = db.inactive_members(conn)
        for m in members:  # the roster as ADO gives it; the dashboard hides the inactive ones
            m["active"] = m["email"].lower() not in inactive
        return {"snapshot_date": snapshot_date, "teams": teams, "members": members}

    @app.get("/api/work-items/latest")
    def work_items_latest(
        request: Request,
        state: str | None = None,
        type: str | None = None,  # noqa: A002 (public query parameter name)
        assignee: str | None = Query(None, description="Email, or 'unassigned'"),
        horizon: str | None = Query(None, description="overdue|due_soon|next_2_weeks|later|missing"),
        alert: str | None = Query(None, description="any|none|stall|deadline_risk"),
        stage: str | None = Query(None, description="dev|qa_automation|qa_signoff|signed_off"),
        drift: str | None = Query(None, description="late|at_risk|on_track|no_date|done"),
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
            rows, state=state, work_item_type=type, assignee=assignee, horizon=horizon, alert=alert, q=q,
            stage=stage, drift=drift,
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

    @app.get("/api/work-items/target-dates", response_model=None)
    def target_dates_export(
        request: Request, format: Literal["csv", "json"] = "csv"  # noqa: A002 (public query parameter name)
    ) -> Response | dict[str, Any]:
        """The latest snapshot's work items with the milestone dates in effect: the sheet to fill in Excel."""
        ctx = _ctx(request)
        with db.session(ctx.db_path) as conn:
            snapshot_date = db.latest_snapshot_date(conn)
            if snapshot_date is None:
                raise HTTPException(status_code=409, detail="No ADO snapshot yet: run Sync ADO first.")
            rows = td.export_rows(conn, ctx.config, snapshot_date)
        if format == "json":
            return {"snapshot_date": snapshot_date, "columns": list(td.EXPORT_COLUMNS), "items": rows}
        return Response(td.render_export_csv(rows), media_type="text/csv; charset=utf-8", headers={
            "Content-Disposition": f'attachment; filename="{td.export_filename(snapshot_date)}"',
            "Cache-Control": "no-store"})

    @app.post("/api/work-items/target-dates")
    async def target_dates_import(request: Request, dry_run: bool = False) -> dict[str, Any]:
        """Read an edited sheet (the CSV file as the request body). All or nothing; then refresh drift alerts."""
        ctx = _ctx(request)
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > td.MAX_UPLOAD_BYTES:
                raise HTTPException(status_code=413, detail="The file is larger than 2 MB.")
        source = unquote(request.headers.get("x-file-name") or "upload")
        try:
            result = await run_in_threadpool(td.import_sheet, ctx.config, ctx.db_path, bytes(body),
                                             source=source, dry_run=dry_run)
        except td.SheetError as exc:
            raise HTTPException(status_code=400, detail=exc.to_dict()) from exc
        result["summary"] = td.describe(result)
        changed = not dry_run and (result["set"] or result["changed"] or result["cleared"])
        if changed:  # deadline-risk alerts and the digest use these dates: evaluate the latest snapshot again
            try:
                drift = await run_in_threadpool(evaluate_drift, ctx.config, ctx.db_path)
                result["drift"] = {"snapshot_date": drift.snapshot_date, "alerts": drift.alert_count}
            except NoSnapshotError:
                result["drift"] = None
            except Exception as exc:  # the dates are saved either way; say why the alerts were not refreshed
                logger.exception("Drift evaluation after a target-date import failed")
                result["drift_error"] = f"Dates saved, but drift evaluation failed: {exc}"
        return result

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

    @app.get("/api/settings/members")
    def members_settings(request: Request) -> dict[str, Any]:
        """Who is active: the ADO roster and earlier members, with the inactive ones the lead marked."""
        ctx = _ctx(request)
        with db.session(ctx.db_path) as conn:
            return ts.members_view(conn, ctx.config)

    @app.post("/api/settings/members")
    def members_settings_save(request: Request, body: MemberStatusChange) -> dict[str, Any]:
        """Mark members active or inactive (stored in SQLite only), then evaluate drift again."""
        ctx = _ctx(request)
        with db.session(ctx.db_path) as conn:
            try:
                result = ts.save_members(conn, ctx.config, body.changes, now=db.utc_now_iso())
            except ts.SettingsError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        logger.info("Members marked inactive: %d; active again: %d; inactive now: %d",
                    len(result["deactivated"]), len(result["activated"]), result["inactive"])
        if result["activated"] or result["deactivated"]:
            result.update(refresh_drift(ctx, "member"))
        return result

    @app.get("/api/settings/stages")
    def stages_settings(request: Request) -> dict[str, Any]:
        """Each ADO state's delivery stage and whether it comes from the YAML or the dashboard."""
        ctx = _ctx(request)
        with db.session(ctx.db_path) as conn:
            return ts.stages_view(conn, ctx.config)

    @app.post("/api/settings/stages")
    def stages_settings_save(request: Request, body: StageChange) -> dict[str, Any]:
        """Set the stage of ADO states (stored in SQLite only; the YAML is not changed), then evaluate drift again."""
        ctx = _ctx(request)
        with db.session(ctx.db_path) as conn:
            try:
                result = ts.save_stages(conn, ctx.config, body.stages, now=db.utc_now_iso())
            except ts.SettingsError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        logger.info("Stages set on the dashboard: %d; back to the YAML: %d",
                    len(result["set"]), len(result["back_to_yaml"]))
        if result["changed"]:
            result.update(refresh_drift(ctx, "stage"))
        return result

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

    @app.post("/api/ingest/circleback")
    def ingest_circleback(request: Request, force: bool = False) -> Any:
        """Poll Circleback (``api_poll`` mode) or re-run pending reconciliations (``webhook`` mode)."""
        ctx = _ctx(request)
        try:
            summary = run_circleback_ingest(ctx.config, ctx.secrets, ctx.db_path, force=force)
        except (CirclebackDisabledError, IngestAlreadyRunning) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ExternalLLMNotAllowedError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (CirclebackConfigurationError, LLMConfigurationError) as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except CirclebackError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        if summary.status == "failed":
            return JSONResponse({"detail": summary.error, "summary": summary.to_dict()}, status_code=502)
        return summary.to_dict()

    @app.post("/api/webhooks/circleback", status_code=202)
    async def circleback_webhook(request: Request, background: BackgroundTasks) -> JSONResponse:
        """Circleback automation webhook. Exists only with ``circleback.mode: webhook``."""
        ctx = _ctx(request)
        cb = ctx.config.circleback
        if not (cb.enabled and cb.mode == "webhook"):
            raise HTTPException(status_code=404, detail="Not Found")
        secret = ctx.secrets.circleback_webhook_secret
        if secret is None:
            raise HTTPException(
                status_code=503, detail="CIRCLEBACK_WEBHOOK_SECRET is not set; refusing unsigned input."
            )
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > MAX_WEBHOOK_BODY_BYTES:
            raise HTTPException(status_code=413, detail="Payload too large")
        body = await request.body()
        if len(body) > MAX_WEBHOOK_BODY_BYTES:
            raise HTTPException(status_code=413, detail="Payload too large")
        if not verify_signature(secret.get_secret_value(), body, request.headers.get(SIGNATURE_HEADER)):
            raise HTTPException(status_code=401, detail="Missing or invalid X-Signature")
        try:
            payload = json.loads(body)
            results = await run_in_threadpool(
                store_payloads, ctx.config, ctx.db_path, [payload], source="webhook"
            )
        except (ValueError, CirclebackPayloadError) as exc:
            raise HTTPException(status_code=422, detail=f"Unusable meeting payload: {exc}") from exc
        result = results[0]
        if result.status != "ignored":
            background.add_task(_reconcile_in_background, ctx, result.meeting_id)
        return JSONResponse(
            {
                "status": "ignored" if result.status == "ignored" else "accepted",
                "meeting_id": result.meeting_id,
                "stored": result.status,
                "reason": result.reason,
            },
            status_code=202,
        )

    @app.get("/api/standups/recent")
    def standups_recent(request: Request, days: int = Query(14, ge=1, le=90)) -> dict[str, Any]:
        ctx = _ctx(request)
        with db.session(ctx.db_path) as conn:
            return dashboard.standups_api(conn, ctx.config, today=_today(ctx.config), days=days)

    @app.post("/api/notify/run")
    def notify_run(request: Request, dry_run: bool = False) -> Any:
        """Run the notifier now. Without ``dry_run`` it follows the mode: digest, drafts or (all locks) sends."""
        ctx = _ctx(request)
        try:
            summary = run_notifier(ctx.config, ctx.secrets, ctx.db_path, dry_run=dry_run)
        except (NotifierAlreadyRunning, NotEvaluatedError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except GraphConfigurationError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except GraphError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        if summary.status == "failed":
            return JSONResponse({"detail": summary.error, "summary": summary.to_dict()}, status_code=502)
        return summary.to_dict()

    @app.get("/api/notifications")
    def notifications(
        request: Request,
        limit: int = Query(100, ge=1, le=1000),
        status: str | None = Query(None, description="saved|dry_run|drafted|sent|blocked|skipped_cooldown|failed"),
        recipient: str | None = None,
    ) -> dict[str, Any]:
        ctx = _ctx(request)
        with db.session(ctx.db_path) as conn:
            rows = db.list_notifications(conn, limit=limit, status=status, recipient_email=recipient)
        return {"count": len(rows), "notifications": rows}

    def _weekly(ctx: AppContext, member: str, week: str | None) -> dict[str, Any]:
        cfg = ctx.config
        today = _today(cfg)
        try:
            span = wr.Week.parse(week, today)
            with db.session(ctx.db_path) as conn:
                return wr.build_weekly_report(conn, cfg, member, span, today=today)
        except wr.WeekError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid week: {exc}") from exc
        except wr.UnknownMemberError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/reports/weekly")
    def weekly_report_api(
        request: Request,
        member: str = Query(..., description="The member's email"),
        week: str | None = Query(None, description="Any day of the week (YYYY-MM-DD); default: this week"),
        format: Literal["json", "csv", "text"] = "json",  # noqa: A002 (public query parameter name)
        rows: Literal["week", "daily"] = Query("week", description="CSV: one row per item, or per standup line"),
    ) -> Any:
        """One member's weekly summary, built from stored snapshots, standups and the stored gist (no LLM call)."""
        report = _weekly(_ctx(request), member, week)
        if format == "csv":
            name = wr.filename(report, "csv" if rows == wr.LAYOUT_WEEK else "daily.csv")
            return Response(wr.render_csv(report, rows), media_type="text/csv; charset=utf-8",
                            headers={"Content-Disposition": f'attachment; filename="{name}"'})
        if format == "text":
            return PlainTextResponse(wr.render_text(report))
        return report

    @app.post("/api/reports/weekly/gist")
    def weekly_gist_api(
        request: Request,
        member: str = Query(..., description="The member's email"),
        week: str | None = Query(None, description="Any day of the week (YYYY-MM-DD); default: this week"),
        rewrite: bool = Query(False, description="Write a new gist even if one is written for these standups"),
    ) -> Any:
        """Have the LLM write the gist of a member's week from their standup updates (one call, stored)."""
        ctx = _ctx(request)
        cfg = ctx.config
        today = _today(cfg)
        try:
            span = wr.Week.parse(week, today)
            result = wr.write_weekly_gist(cfg, ctx.secrets, ctx.db_path, member, span, today=today, rewrite=rewrite)
        except wr.WeekError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid week: {exc}") from exc
        except wr.UnknownMemberError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        body = result.to_dict()
        if result.status == "failed":
            return JSONResponse({"detail": body["error"], **body}, status_code=502)
        return body

    @app.get("/api/reports/weekly/overview")
    def weekly_overview(request: Request, weeks: int = Query(wr.OVERVIEW_WEEKS, ge=1, le=12)) -> dict[str, Any]:
        ctx = _ctx(request)
        with db.session(ctx.db_path) as conn:
            return wr.team_overview(conn, ctx.config, today=_today(ctx.config), weeks=weeks)

    @app.get("/reports/weekly", response_class=HTMLResponse)
    def weekly_report_page(request: Request, member: str, week: str | None = None) -> HTMLResponse:
        ctx = _ctx(request)
        cfg = ctx.config
        report = _weekly(ctx, member, week)
        today = _today(cfg)
        with db.session(ctx.db_path) as conn:
            members = [m for m in wr.list_members(conn, cfg, include_inactive=True)
                       if m["active"] or m["email"] == report["member"]["email"]]
            weeks = wr.available_weeks(conn, today)
        current = wr.Week(date.fromisoformat(report["week"]["start"]))
        text = wr.render_text(report)
        mailto, mail_has_body = weekly_mailto(report, text)
        generated = datetime.fromisoformat(report["generated_at"]).astimezone(cfg.tz)
        query = f"/api/reports/weekly?member={quote(report['member']['email'], safe='@')}&week={current.iso}"
        gist = report["gist"]
        written = datetime.fromisoformat(gist["written_at"]).astimezone(cfg.tz) if gist["written_at"] else None
        context = {
            "r": report, "cfg": cfg, "version": __version__, "text": text, "tsv": wr.render_tsv(report),
            "mailto": mailto, "mail_has_body": mail_has_body, "members": members, "weeks": weeks,
            "generated": generated.strftime("%Y-%m-%d %H:%M"), "day_label": wr.day_label,
            "caveats": wr.caveats, "brief": wr.brief,
            "gist_written": written.strftime("%Y-%m-%d %H:%M") if written else None,
            "previous": current.previous().iso if any(w.start < current.start for w in weeks) else None,
            "next": current.next().iso if current.next().start <= today else None,
            "csv_url": f"{query}&format=csv", "daily_csv_url": f"{query}&format=csv&rows=daily",
            "gist_url": f"/api/reports/weekly/gist?member={quote(report['member']['email'], safe='@')}"
                        f"&week={current.iso}",
        }
        return TEMPLATES.TemplateResponse(request, "weekly_report.html", context)

    @app.get("/api/governance")
    def governance(request: Request) -> dict[str, Any]:
        return governance_status(_ctx(request))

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
            today = _today(cfg)
            standups = dashboard.standups_view(conn, cfg, today=today, snapshot_date=snapshot_date)
            notices = dashboard.notifications_view(conn, cfg, governance_status(ctx))
            reports = dashboard.weekly_reports_view(conn, cfg, today=today)
            sheet_runs = db.recent_runs(conn, run_type=td.RUN_TYPE, limit=1)
            settings = {"members": ts.members_view(conn, cfg), "stages": ts.stages_view(conn, cfg)}
        sheet = {**(view["sheet"] if view else {}), "last_import": sheet_runs[0] if sheet_runs else None}
        context = {
            "version": __version__,
            "cfg": cfg,
            "llm": llm_status(cfg),
            "mode": governance_mode(cfg, today).to_dict(),
            "today": today.isoformat(),
            "snapshot_date": snapshot_date,
            "teams": teams,
            "view": view,
            "has_digest": has_digest,
            "last_run": runs[0] if runs else None,
            "workitem_url": workitem_base_url(cfg),
            "standups": standups,
            "notices": notices,
            "reports": reports,
            "sheet": sheet,
            "settings": settings,
        }
        return TEMPLATES.TemplateResponse(request, "dashboard.html", context)

    return app


app = create_app()
