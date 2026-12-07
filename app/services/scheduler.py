"""Phase 4: the in-process daily schedule (APScheduler ``BackgroundScheduler``, lead time zone).

Built only when ``schedule.enabled`` is true; a job whose cron is null is left out. Each job runs
one pipeline step and logs (never raises) failures; every step also records its own ``sync_runs``
row. Because the scheduler lives in the web process, uvicorn must run with a single worker.

``run_daily`` chains the same steps once, in order (used by ``python -m app.cli run-daily``).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from app.config import AppConfig, Secrets
from app.services.delta_engine import evaluate_drift
from app.services.notifier import run_notifier
from app.services.standup_ingest import run_circleback_ingest
from app.services.sync_service import run_ado_sync

logger = logging.getLogger(__name__)

JOB_LABELS = {
    "ado_sync": "Sync ADO",
    "circleback_ingest": "Ingest Circleback standups",
    "drift_eval": "Evaluate drift",
    "notifier": "Run notifier",
}
MISFIRE_GRACE_SECONDS = 3600


def _step(name: str, cfg: AppConfig, secrets: Secrets, db_path: str | Path, *, dry_run: bool = False) -> Any:
    if name == "ado_sync":
        return run_ado_sync(cfg, secrets, db_path)
    if name == "circleback_ingest":
        return run_circleback_ingest(cfg, secrets, db_path, wait=True)
    if name == "drift_eval":
        return evaluate_drift(cfg, db_path)
    if name == "notifier":
        return run_notifier(cfg, secrets, db_path, dry_run=dry_run, wait=True)
    raise ValueError(f"unknown job {name!r}")


def _job(name: str, cfg: AppConfig, secrets: Secrets, db_path: str | Path) -> Callable[[], None]:
    def run() -> None:
        if name == "circleback_ingest" and not cfg.circleback.enabled:
            logger.info("Scheduled Circleback ingestion skipped: circleback.enabled is false")
            return
        try:
            result = _step(name, cfg, secrets, db_path)
            logger.info("Scheduled %s finished: %s", name, getattr(result, "status", "ok"))
        except Exception:  # noqa: BLE001 (a failed step must not kill the scheduler thread)
            logger.exception("Scheduled %s failed", name)

    run.__name__ = f"scheduled_{name}"
    return run


def build_scheduler(cfg: AppConfig, secrets: Secrets, db_path: str | Path) -> BackgroundScheduler | None:
    """A configured (not yet started) scheduler, or ``None`` when ``schedule.enabled`` is false."""
    if not cfg.schedule.enabled:
        return None
    scheduler = BackgroundScheduler(timezone=cfg.tz)
    for name, cron in cfg.schedule.jobs().items():
        scheduler.add_job(
            _job(name, cfg, secrets, db_path),
            CronTrigger.from_crontab(cron, timezone=cfg.tz),
            id=name,
            name=JOB_LABELS[name],
            max_instances=1,
            coalesce=True,
            misfire_grace_time=MISFIRE_GRACE_SECONDS,
        )
    return scheduler


def describe_schedule(cfg: AppConfig, scheduler: BackgroundScheduler | None) -> dict[str, Any]:
    """Configured jobs and, when the scheduler is running, their next run times (lead time zone)."""
    jobs = []
    running = {job.id: job for job in scheduler.get_jobs()} if scheduler is not None else {}
    for name, cron in cfg.schedule.jobs().items():
        job = running.get(name)
        next_run = getattr(job, "next_run_time", None) if job else None
        jobs.append({
            "id": name,
            "label": JOB_LABELS[name],
            "cron": cron,
            "next_run": next_run.astimezone(cfg.tz).isoformat(timespec="minutes") if next_run else None,
            "skipped": name == "circleback_ingest" and not cfg.circleback.enabled,
        })
    return {"enabled": cfg.schedule.enabled, "running": bool(scheduler and scheduler.running),
            "timezone": cfg.lead.timezone, "jobs": jobs}


@dataclass
class DailyResult:
    started_at: str
    steps: dict[str, dict[str, Any]] = field(default_factory=dict)
    status: str = "success"

    def to_dict(self) -> dict[str, Any]:
        return {"started_at": self.started_at, "status": self.status, "steps": self.steps}


def run_daily(
    cfg: AppConfig, secrets: Secrets, db_path: str | Path, *, dry_run: bool = False, now: datetime | None = None
) -> DailyResult:
    """Sync ADO → ingest standups (if enabled) → evaluate drift → notifier, once.

    A failed step is recorded and the chain continues, except that the notifier is skipped when
    drift could not be evaluated. The notifier also refuses stale ADO data on its own
    (``notifier.max_snapshot_age_days``), so a failed sync never produces check-ins from old data.
    """
    result = DailyResult(started_at=(now or datetime.now(cfg.tz)).isoformat(timespec="seconds"))
    for name in ("ado_sync", "circleback_ingest", "drift_eval", "notifier"):
        if name == "circleback_ingest" and not cfg.circleback.enabled:
            result.steps[name] = {"status": "skipped", "reason": "circleback.enabled is false"}
            continue
        if name == "notifier" and result.steps.get("drift_eval", {}).get("status") != "success":
            result.steps[name] = {"status": "skipped", "reason": "drift was not evaluated"}
            result.status = "failed"
            continue
        try:
            out = _step(name, cfg, secrets, db_path, dry_run=dry_run)
            data = out.to_dict() if hasattr(out, "to_dict") else {}
            data.setdefault("status", "success")
            result.steps[name] = data
            if data["status"] != "success":
                result.status = "failed"
        except Exception as exc:  # noqa: BLE001 (reported per step; the chain decides what to skip)
            logger.error("Daily %s failed: %s", name, exc)
            result.steps[name] = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}
            result.status = "failed"
    return result
