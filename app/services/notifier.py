"""Phase 4: the transparent notifier. Lead digest always; member check-ins only under the email policy.

Modes (``governance_mode``), from ``lead_governance.leave_mode``:

* **calibration** (leave mode off): the Lead Digest is recorded as ``saved``. Members are never
  emailed; with ``notifier.calibration_previews`` the would-be check-ins are recorded as
  ``dry_run`` previews so the lead can calibrate the rules.
* **leave_draft** (leave mode on, but auto-send off or today outside the window): check-ins are
  saved as Outlook Drafts in the sender mailbox and are never sent.
* **leave_send** (all three locks hold): check-ins are sent through ``/sendMail`` with a
  :class:`~app.clients.graph_client.SendPermit`, CC'ing the acting backup.

Without usable Graph credentials, or with ``dry_run=True``, nothing leaves the process: each
check-in is recorded as ``dry_run``. Every decision (including cooldown skips, blocks and failures)
is written to ``notification_audit``. The notifier reads the persisted ``drift_alerts`` of the
latest *evaluated* snapshot, skips unassigned alerts, excluded identities and the lead, and never
calls Graph while a SQLite write transaction is open.
"""

from __future__ import annotations

import logging
import threading
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from app import db
from app.clients.graph_client import (
    AUTOMATED_DISCLOSURE,
    SUBJECT_PREFIX,
    GraphAuthError,
    GraphClient,
    GraphError,
    LockState,
    OutgoingMessage,
    SendBlockedError,
    create_graph_client,
    graph_status,
    issue_send_permit,
    send_locks,
)
from app.config import AppConfig, Secrets
from app.services import delta_engine as de
from app.services.sync_service import RUN_TYPE as SYNC_RUN_TYPE
from app.services.sync_service import is_excluded

logger = logging.getLogger(__name__)

RUN_TYPE = "notifier"
MODE_CALIBRATION, MODE_LEAVE_DRAFT, MODE_LEAVE_SEND = "calibration", "leave_draft", "leave_send"
MODE_DRY_RUN = "dry_run"  # audit rows of an explicitly requested dry run
DELIVERY_NONE, DELIVERY_DRY_RUN, DELIVERY_DRAFT, DELIVERY_SEND = "none", "dry_run", "draft", "send"
SEVERITY_RANK = {"low": 1, "medium": 2, "high": 3}
LOCK_WAIT_SECONDS = 600

_notifier_lock = threading.Lock()


class NotifierAlreadyRunning(Exception):
    """Another notifier run holds the lock."""


class NotEvaluatedError(Exception):
    """There is no evaluated ADO snapshot to notify about (or it was re-synced after the evaluation)."""


# =========================================================================== mode


@dataclass(frozen=True)
class GovernanceMode:
    key: str  # calibration | leave_draft | leave_send
    label: str
    locks: LockState
    backup: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "backup": self.backup,
            "send_allowed": self.locks.all_hold,
            "locks": {
                "leave_enabled": self.locks.leave_enabled,
                "auto_send": self.locks.auto_send,
                "in_window": self.locks.in_window,
                "start_date": self.locks.start_date.isoformat() if self.locks.start_date else None,
                "end_date": self.locks.end_date.isoformat() if self.locks.end_date else None,
                "today": self.locks.today.isoformat(),
            },
            "blocking_reasons": self.locks.blocking_reasons(),
        }


def governance_mode(cfg: AppConfig, today: date) -> GovernanceMode:
    """The notifier's mode for ``today`` (lead time zone). The single source for the dashboard and CLI."""
    leave = cfg.lead_governance.leave_mode
    locks = send_locks(leave, today)
    if not locks.leave_enabled:
        return GovernanceMode(MODE_CALIBRATION, "Calibration: lead digest only, members are never emailed",
                              locks, leave.acting_backup_email)
    if locks.all_hold:
        label = "Leave window active: check-ins are sent automatically (backup CC'd)"
        return GovernanceMode(MODE_LEAVE_SEND, label, locks, leave.acting_backup_email)
    if locks.in_window:
        label = "Leave window active: check-ins are saved as Outlook drafts only"
    else:
        label = f"Leave mode set for {leave.start_date} to {leave.end_date}; today is outside it: drafts only"
    return GovernanceMode(MODE_LEAVE_DRAFT, label, locks, leave.acting_backup_email)


# =========================================================================== messages


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _alert_key(alert: Mapping[str, Any]) -> tuple[Any, ...]:
    return (-SEVERITY_RANK.get(alert["severity"], 0), de._TYPE_ORDER.get(alert["alert_type"], 9),
            alert["work_item_id"] or 0, alert["id"])


def build_checkin(
    cfg: AppConfig,
    *,
    member_email: str,
    member_name: str,
    alerts: Sequence[Mapping[str, Any]],
    snapshot_date: str,
    titles: Mapping[int, str],
) -> OutgoingMessage:
    """A factual, plain-text check-in. Never written as the lead (no first person), always disclosed."""
    leave = cfg.lead_governance.leave_mode
    opts = cfg.lead_governance.notifier
    lead = cfg.lead.display_name
    backup = leave.acting_backup_email
    ordered = sorted(alerts, key=_alert_key)
    shown = ordered[: opts.max_items_per_message]
    uses_standups = any(a["alert_type"] in de.STANDUP_ALERT_TYPES for a in shown)

    if leave.start_date and leave.end_date:
        away = f"{lead} is out of office from {leave.start_date} to {leave.end_date}."
    else:
        away = f"{lead} is out of office."
    backup_line = (f"{backup} is the acting backup and is copied on this message." if backup
                   else "No acting backup is configured yet.")
    sources = "Azure DevOps and Circleback standup notes" if uses_standups else "Azure DevOps"
    lines = [
        f"Hello {member_name},",
        "",
        f"{AUTOMATED_DISCLOSURE} {away} {backup_line}",
        "",
        f"It was generated from {sources} by fixed rules, without human review, so it can be out of date. "
        "It is not an assessment of anyone's work.",
        "",
        f"What the board shows as of {snapshot_date}:",
        "",
    ]
    base_url = de.workitem_base_url(cfg)
    for n, alert in enumerate(shown, start=1):
        label = de.ALERT_TYPE_LABELS.get(alert["alert_type"], alert["alert_type"])
        severity = de.SEVERITY_LABELS.get(alert["severity"], alert["severity"])
        wid = alert["work_item_id"]
        if wid:
            title = titles.get(wid) or (alert.get("details") or {}).get("title") or ""
            lines.append(f"{n}. #{wid} {title}".rstrip())
            lines.append(f"   {label} ({severity}): {alert['summary']}")
            if opts.include_work_item_links:
                lines.append(f"   {base_url}{wid}")
        else:
            lines.append(f"{n}. {label} ({severity}): {alert['summary']}")
    if len(ordered) > len(shown):
        lines.append(f"... and {_plural(len(ordered) - len(shown), 'more item')} on the board.")
    contact = f"please contact {backup}" if backup else "please contact the team"
    if backup and opts.reply_to_backup:
        contact += " (replies to this message go to them)"
    lines += [
        "",
        f"If the board is already up to date, nothing else is needed: updating the work items in Azure DevOps "
        f"is enough. For blockers or questions, {contact}.",
        "",
        "Delivery Governance Engine (automated check-in)",
    ]
    cc = [backup] if backup else []
    if opts.cc_lead and cfg.lead.email not in cc:
        cc.append(cfg.lead.email)
    subject = f"{SUBJECT_PREFIX} {_plural(len(ordered), 'item')} to review ({snapshot_date})"
    reply_to = (backup,) if backup and opts.reply_to_backup else ()
    return OutgoingMessage(to=member_email, subject=subject, body="\n".join(lines), cc=tuple(cc),
                           reply_to=reply_to)


def select_alerts(cfg: AppConfig, alerts: Sequence[Mapping[str, Any]]) -> dict[str, list[Mapping[str, Any]]]:
    """``member email → alerts`` that should reach that member (types, minimum severity, exclusions)."""
    opts = cfg.lead_governance.notifier
    minimum = SEVERITY_RANK[opts.min_severity]
    lead = cfg.lead.email.lower()
    selected: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for alert in alerts:
        email = (alert.get("member_email") or "").lower()
        if not email or email == lead or is_excluded(email, cfg.ado.exclude_emails):
            continue  # unassigned work, the lead, and excluded identities never get check-ins
        if alert["alert_type"] not in opts.alert_types or SEVERITY_RANK.get(alert["severity"], 0) < minimum:
            continue
        selected[email].append(alert)
    return dict(sorted(selected.items()))


# =========================================================================== run


@dataclass
class NotifySummary:
    run_id: int
    mode: str
    delivery: str  # none | dry_run | draft | send
    snapshot_date: str
    graph: dict[str, Any]
    dry_run_reason: str | None = None
    digest_saved: bool = False
    members: int = 0
    sent: int = 0
    drafted: int = 0
    dry_run: int = 0
    skipped_cooldown: int = 0
    blocked: int = 0
    failed: int = 0
    audit_ids: list[int] = field(default_factory=list)
    status: str = "success"
    error: str | None = None

    def count(self, status: str) -> None:
        if hasattr(self, status) and isinstance(getattr(self, status), int):
            setattr(self, status, getattr(self, status) + 1)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _parse(stamp: str) -> datetime:
    value = datetime.fromisoformat(stamp)
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _evaluated_snapshot(conn: Any) -> str:
    snapshot = db.latest_snapshot_date(conn)
    if snapshot is None:
        raise NotEvaluatedError("No ADO snapshot yet: run Sync ADO and Evaluate drift first.")
    evaluation = db.latest_run(conn, de.RUN_TYPE, snapshot_date=snapshot)
    if evaluation is None:
        raise NotEvaluatedError(f"Drift has not been evaluated for snapshot {snapshot}: run Evaluate drift first.")
    sync = db.latest_run(conn, SYNC_RUN_TYPE, snapshot_date=snapshot)
    if sync and (evaluation["finished_at"], evaluation["id"]) < (sync["finished_at"], sync["id"]):
        raise NotEvaluatedError(
            f"Snapshot {snapshot} was re-synced after its drift evaluation: run Evaluate drift first."
        )
    return snapshot


def run_notifier(
    cfg: AppConfig,
    secrets: Secrets,
    db_path: str | Path,
    *,
    dry_run: bool = False,
    graph: GraphClient | None = None,
    now: datetime | None = None,
    wait: bool = False,
) -> NotifySummary:
    """Record the lead digest and handle member check-ins for the latest evaluated snapshot."""
    acquired = _notifier_lock.acquire(timeout=LOCK_WAIT_SECONDS) if wait else _notifier_lock.acquire(blocking=False)
    if not acquired:
        raise NotifierAlreadyRunning("The notifier is already running; try again shortly.")
    try:
        return _run(cfg, secrets, db_path, dry_run=dry_run, graph=graph, now=now or datetime.now(UTC))
    finally:
        _notifier_lock.release()


def _run(
    cfg: AppConfig, secrets: Secrets, db_path: str | Path, *, dry_run: bool, graph: GraphClient | None,
    now: datetime,
) -> NotifySummary:
    today = now.astimezone(cfg.tz).date()
    stamp = now.astimezone(UTC).isoformat(timespec="seconds")
    mode = governance_mode(cfg, today)
    opts = cfg.lead_governance.notifier
    with db.session(db_path) as conn:
        snapshot = _evaluated_snapshot(conn)
        alerts = db.list_drift_alerts(conn, snapshot)
        digest = db.get_digest(conn, snapshot)
        names = {m["email"]: m["display_name"] for m in db.list_roster(conn, snapshot)}
        titles = {i["work_item_id"]: i["title"] for i in db.list_work_items(conn, snapshot)}
        already_saved = db.digest_saved(conn, snapshot)
        run_id = db.start_run(conn, RUN_TYPE, snapshot, stamp)

    status = graph_status(cfg, secrets)
    summary = NotifySummary(run_id=run_id, mode=mode.key, delivery=DELIVERY_NONE, snapshot_date=snapshot,
                            graph=status)
    owns_graph = False
    try:
        # ---------------------------------------------------------------- the lead digest
        if digest is not None and not dry_run:
            if not already_saved:
                summary.audit_ids.append(_audit(db_path, {
                    "run_id": run_id, "created_at": stamp, "snapshot_date": snapshot,
                    "notification_type": "lead_digest", "mode": mode.key, "recipient_email": cfg.lead.email,
                    "subject": f"Daily Lead Calibration Digest {snapshot}", "body": digest["markdown"],
                    "status": "saved", "alert_ids": [a["id"] for a in alerts],
                    "reason": "Saved for the dashboard and /api/digest/latest; never emailed",
                }))
            summary.digest_saved = True

        # ---------------------------------------------------------------- how check-ins are delivered
        if dry_run:
            delivery, summary.dry_run_reason = DELIVERY_DRY_RUN, "dry run requested"
        elif mode.key == MODE_CALIBRATION:
            delivery = DELIVERY_DRY_RUN if opts.calibration_previews else DELIVERY_NONE
            summary.dry_run_reason = "calibration mode: previews only, members are never emailed"
        else:
            if graph is None:
                graph = create_graph_client(cfg, secrets)
                owns_graph = graph is not None
            if graph is None:
                delivery, summary.dry_run_reason = DELIVERY_DRY_RUN, f"Outlook unavailable: {status['reason']}"
            else:
                delivery = DELIVERY_SEND if mode.key == MODE_LEAVE_SEND else DELIVERY_DRAFT
        summary.delivery = delivery
        if delivery == DELIVERY_NONE:
            return summary

        # ---------------------------------------------------------------- member check-ins
        stale_reason = None
        age = (today - date.fromisoformat(snapshot)).days
        if delivery in (DELIVERY_DRAFT, DELIVERY_SEND) and age > opts.max_snapshot_age_days:
            stale_reason = (f"ADO snapshot {snapshot} is {_plural(age, 'day')} old "
                            f"(notifier.max_snapshot_age_days: {opts.max_snapshot_age_days}); run Sync ADO first")
        row_mode = MODE_DRY_RUN if dry_run else mode.key
        broken: str | None = None
        for email, member_alerts in select_alerts(cfg, alerts).items():
            summary.members += 1
            message = build_checkin(cfg, member_email=email, member_name=names.get(email, email),
                                    alerts=member_alerts, snapshot_date=snapshot, titles=titles)
            row = {
                "run_id": run_id, "created_at": stamp, "snapshot_date": snapshot,
                "notification_type": "member_checkin", "mode": row_mode, "recipient_email": email,
                "cc": message.cc, "subject": message.subject, "body": message.body,
                "alert_ids": [a["id"] for a in member_alerts],
            }
            outcome, reason, message_id = _deliver(
                cfg, db_path, graph, message, delivery=delivery, today=today, now=now,
                stale_reason=stale_reason, broken=broken, dry_run_reason=summary.dry_run_reason,
            )
            if outcome == "failed" and reason and reason.startswith("Graph authentication failed"):
                broken = reason
            summary.count(outcome)
            summary.audit_ids.append(_audit(db_path, {**row, "status": outcome, "reason": reason,
                                                      "graph_message_id": message_id}))
        if summary.failed:
            summary.status = "failed"
            summary.error = broken or f"{_plural(summary.failed, 'check-in')} could not be delivered"
        return summary
    except Exception as exc:
        summary.status, summary.error = "failed", f"{type(exc).__name__}: {exc}"
        raise
    finally:
        if owns_graph and graph is not None:
            graph.close()
        with db.session(db_path) as conn, db.transaction(conn):
            db.finish_run(conn, run_id, status=summary.status, finished_at=db.utc_now_iso(),
                          summary=summary.to_dict(), error=summary.error)
        logger.info(
            "Notifier (%s, %s) for %s: %d member(s); %d sent, %d drafted, %d dry-run, %d cooldown, %d blocked, "
            "%d failed", summary.mode, summary.delivery, snapshot, summary.members, summary.sent, summary.drafted,
            summary.dry_run, summary.skipped_cooldown, summary.blocked, summary.failed,
        )


def _audit(db_path: str | Path, row: Mapping[str, Any]) -> int:
    with db.session(db_path) as conn, db.transaction(conn):
        return db.insert_notification(conn, row)


def _cooldown_reason(db_path: str | Path, email: str, status: str, hours: float, now: datetime) -> str | None:
    with db.session(db_path) as conn:
        last = db.last_notification_at(conn, email, status)
    if last is None:
        return None
    since = now - _parse(last)
    if since < timedelta(hours=hours):
        verb = "sent" if status == "sent" else "drafted"
        return f"last check-in {verb} {last} ({since.total_seconds() / 3600:.1f}h ago); cooldown is {hours:g}h"
    return None


def _deliver(
    cfg: AppConfig,
    db_path: str | Path,
    graph: GraphClient | None,
    message: OutgoingMessage,
    *,
    delivery: str,
    today: date,
    now: datetime,
    stale_reason: str | None,
    broken: str | None,
    dry_run_reason: str | None,
) -> tuple[str, str | None, str | None]:
    """``(audit status, reason, graph message id)`` for one check-in. Graph is called only from here."""
    if delivery == DELIVERY_DRY_RUN:
        return "dry_run", dry_run_reason, None
    if stale_reason:
        return "blocked", stale_reason, None
    if broken:
        return "failed", f"not attempted: {broken}", None
    assert graph is not None
    opts = cfg.lead_governance.notifier
    if delivery == DELIVERY_SEND:
        cooldown = _cooldown_reason(db_path, message.to, "sent", cfg.thresholds.cooldown_hours_per_member, now)
    else:
        cooldown = _cooldown_reason(db_path, message.to, "drafted", opts.draft_cooldown_hours, now)
    if cooldown:
        return "skipped_cooldown", cooldown, None
    try:
        if delivery == DELIVERY_SEND:
            permit = issue_send_permit(cfg.lead_governance.leave_mode, today, message.to)
            graph.send_mail(message, permit)
            return "sent", None, None
        return "drafted", "saved in the sender mailbox's Drafts folder (not sent)", graph.create_draft(message)
    except SendBlockedError as exc:
        return "blocked", str(exc), None
    except GraphAuthError as exc:
        logger.error("Outlook authentication failed: %s", exc)
        return "failed", f"Graph authentication failed: {exc}", None
    except GraphError as exc:
        logger.warning("Outlook delivery failed for one check-in: %s", exc)
        return "failed", str(exc), None
