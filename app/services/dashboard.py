"""View model for the server-rendered dashboard and the filterable work-items API.

Pure data shaping over a stored snapshot: no HTTP and no writes. Per-item insights (target-date
horizon, working days idle) are computed live by the deterministic engine; drift alerts come
from the persisted ``drift_alerts`` rows, which are what the digest and (in Phase 4) the
notifier act on.
"""

from __future__ import annotations

import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime, timedelta
from typing import Any, Literal

from app import db
from app.config import AppConfig
from app.services import delta_engine as de
from app.services import mentions
from app.services import milestones as ms
from app.services import reconciler as rc
from app.services import weekly_report as wr
from app.services.notifier import RUN_TYPE as NOTIFIER_RUN_TYPE
from app.services.standup_ingest import RUN_TYPE as INGEST_RUN_TYPE
from app.services.sync_service import RUN_TYPE as SYNC_RUN_TYPE

# Status colour role (icon + label, never colour alone) for each severity and horizon bucket.
SEVERITY_STATUS = {de.SEVERITY_HIGH: "critical", de.SEVERITY_MEDIUM: "warning", de.SEVERITY_LOW: "warning"}
HORIZON_STATUS = {de.HZ_OVERDUE: "critical", de.HZ_DUE_SOON: "warning", de.HZ_MISSING: "serious"}
# Stage drift status and milestone status → status colour role (None = neutral text, no colour).
DRIFT_STATUS = {ms.LATE: "critical", ms.AT_RISK: "warning", ms.NO_DATE: "serious", ms.DONE: "good", ms.ON_TRACK: None}
MILESTONE_STATUS = {ms.LATE: "critical", ms.AT_RISK: "warning", ms.REACHED: "good"}
ALERT_FILTERS = (("any", "Any alert"), ("none", "No alerts"), (de.ALERT_STALL, "Stall"),
                 (de.ALERT_DEADLINE, "Deadline risk"), ("silent_slippage", "Silent slippage"))
# Standup reconciliation status → (status colour role, label); always rendered with an icon.
RECON_STATUS = {"success": ("good", "Reconciled"), "failed": ("critical", "Failed")}
STANDUP_WINDOW_DAYS = 14
# Notification audit status → (status colour role or None for neutral, label). Coloured ones get an icon too.
AUDIT_STATUS = {
    "sent": ("good", "Sent"),
    "drafted": ("good", "Draft saved"),
    "dry_run": (None, "Dry run"),
    "saved": (None, "Digest saved"),
    "skipped": (None, "Skipped"),
    "skipped_cooldown": ("warning", "Cooldown"),
    "blocked": ("serious", "Blocked"),
    "failed": ("critical", "Failed"),
}
AUDIT_MODE_LABELS = {"calibration": "Calibration", "leave_draft": "Leave: drafts", "leave_send": "Leave: send",
                     "dry_run": "Dry run"}
NOTIFICATION_LIMIT = 200
# Per-meeting state on the Standups tab → (status colour role, label, what to do about it).
MEETING_STATE = {
    "reconciled": ("good", "Reconciled", ""),
    "failed": ("critical", "Failed", "The LLM extraction failed for at least one member; it is retried on the next "
                                     "ingestion."),
    "pending": ("warning", "Pending", "Participants matched the roster; click Ingest standups to reconcile them."),
    rc.NO_SNAPSHOT: ("warning", "No ADO snapshot", "There is no ADO snapshot yet. Click Sync ADO, then Ingest "
                                                   "standups."),
    rc.NO_CONTENT: ("warning", "No notes yet", "Circleback has no notes, action items or transcript for this "
                                               "meeting yet; it is picked up when they appear."),
    rc.NO_PARTICIPANTS: ("serious", "No participants", "The meeting lists no attendees and no transcript "
                                                       "speakers, so nobody can be matched to the board."),
    rc.NO_ROSTER_MATCH: ("serious", "No roster match", "Nobody in this meeting is on the ADO roster (the ADO team "
                                                       "members for the area path plus assignees of its active "
                                                       "items, minus exclude_emails). Compare these names and "
                                                       "emails with the Team tab."),
}

SortKey = Literal["id", "title", "type", "state", "assignee", "stage", "remaining", "target", "idle", "alerts"]
SORT_KEYS = {
    "id": lambda r: r["work_item_id"],
    "title": lambda r: r["title"].casefold(),
    "type": lambda r: r["work_item_type"].casefold(),
    "state": lambda r: r["state"].casefold(),
    "assignee": lambda r: (r["assigned_to_name"] or "").casefold(),
    "stage": lambda r: r["insight"]["stage_sort"],
    "remaining": lambda r: r["remaining_work"],
    "target": lambda r: r["target_date"],
    "idle": lambda r: r["insight"]["idle_working_days"],
    "alerts": lambda r: r["insight"]["alert_rank"],
}


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def target_note(horizon: str, working_days: int | None) -> str:
    if horizon == de.HZ_MISSING or working_days is None:
        return ""
    if horizon == de.HZ_OVERDUE:
        return f"{_plural(-working_days, 'working day')} overdue" if working_days else "overdue"
    if working_days == 0:
        return "due today"
    return f"in {_plural(working_days, 'working day')}"


def milestone_note(check: de.MilestoneCheck) -> str:
    """'2 working days late', 'due today', 'in 3 working days', 'reached' or '' (no date)."""
    days = check.working_days
    if check.status == ms.REACHED:
        return "reached"
    if days is None:
        return ""
    if check.status == ms.LATE:
        return f"{_plural(-days, 'working day')} late" if days else "late"
    return "due today" if days == 0 else f"in {_plural(days, 'working day')}"


def decorate_alert(alert: Mapping[str, Any], names: Mapping[str, str], titles: Mapping[int, str]) -> dict[str, Any]:
    row = de.alert_dict(alert, names, titles)
    row.update(
        id=alert.get("id"),
        severity_label=de.SEVERITY_LABELS.get(row["severity"], row["severity"]),
        status=SEVERITY_STATUS.get(row["severity"], "warning"),
        rank=de.SEVERITY_RANK.get(row["severity"], 0),
    )
    return row


def _alert_phrase(alerts: Sequence[Mapping[str, Any]]) -> str:
    counts = Counter(a["type_label"] for a in alerts)
    return " · ".join(f"{n} {label.lower() if not label.startswith('WIP') else label}" for label, n in counts.items())


def item_rows(
    analysis: de.DriftAnalysis, alerts: Sequence[Mapping[str, Any]], horizon_labels: Mapping[str, str]
) -> list[dict[str, Any]]:
    by_item: dict[int, list[Mapping[str, Any]]] = defaultdict(list)
    for a in alerts:
        if a["work_item_id"]:
            by_item[a["work_item_id"]].append(a)
    rows = []
    for item in analysis.items:
        wid = item["work_item_id"]
        ins = analysis.insights[wid]
        mine = sorted(by_item.get(wid, []), key=lambda a: -a["rank"])
        rows.append({
            **item,
            "insight": {
                "state_category": ins.state_category,
                "horizon": ins.horizon,
                "horizon_label": horizon_labels[ins.horizon],
                "working_days_to_target": ins.working_days_to_target,
                "target_note": target_note(ins.horizon, ins.working_days_to_target),
                "stage": ins.stage,
                "stage_label": ms.STAGE_LABELS[ins.stage],
                "stage_status": ins.stage_status,
                "stage_status_label": ms.DRIFT_LABELS[ins.stage_status],
                "stage_status_role": DRIFT_STATUS[ins.stage_status],
                # Workflow order, then the worst drift first within a stage.
                "stage_sort": ms.STAGE_ORDER[ins.stage] * 10 + (9 - ms.DRIFT_RANK[ins.stage_status]),
                "milestones": [
                    {**c.to_dict(), "status_label": ms.MILESTONE_STATUS_LABELS[c.status],
                     "role": MILESTONE_STATUS.get(c.status), "note": milestone_note(c)}
                    for c in ins.milestones
                ],
                "idle_working_days": ins.idle_working_days,
                "last_activity": ins.last_activity,
                "unchanged_snapshots": ins.unchanged_snapshots,
                "excluded": ins.excluded,
                "alerts": [a["type"] for a in mine],
                "alert_rank": max((a["rank"] for a in mine), default=0),
            },
            "alerts": mine,
            "assignee_key": (item["assigned_to_email"] or "unassigned").lower(),
            "search": " ".join(
                str(v) for v in (wid, item["title"], item["assigned_to_name"], item["assigned_to_email"]) if v
            ).lower(),
        })
    return rows


def filter_items(
    rows: Iterable[dict[str, Any]],
    *,
    state: str | None = None,
    work_item_type: str | None = None,
    assignee: str | None = None,
    horizon: str | None = None,
    alert: str | None = None,
    q: str | None = None,
    stage: str | None = None,
    drift: str | None = None,
) -> list[dict[str, Any]]:
    """Case-insensitive filters shared by the API (the dashboard applies the same ones client-side)."""

    def keep(r: Mapping[str, Any]) -> bool:
        ins = r["insight"]
        if state and r["state"].lower() != state.lower():
            return False
        if work_item_type and r["work_item_type"].lower() != work_item_type.lower():
            return False
        if assignee and r["assignee_key"] != assignee.lower():
            return False
        if horizon and ins["horizon"] != horizon:
            return False
        if stage and ins["stage"] != stage:
            return False
        if drift and ins["stage_status"] != drift:
            return False
        if alert == "any" and not ins["alerts"]:
            return False
        if alert == "none" and ins["alerts"]:
            return False
        if alert not in (None, "", "any", "none") and alert not in ins["alerts"]:
            return False
        return not (q and q.lower() not in r["search"])

    return [r for r in rows if keep(r)]


def sort_items(rows: list[dict[str, Any]], key: str, descending: bool = False) -> list[dict[str, Any]]:
    """Sort by ``key``; blank values (no target date, no estimate) always go last."""
    getter = SORT_KEYS[key]
    present = [r for r in rows if getter(r) is not None]
    blank = [r for r in rows if getter(r) is None]
    return sorted(present, key=getter, reverse=descending) + blank


def build_view(conn: sqlite3.Connection, cfg: AppConfig, snapshot_date: str) -> dict[str, Any]:
    analysis = de.analyze_snapshot(conn, cfg, snapshot_date)
    stored = db.list_drift_alerts(conn, snapshot_date)
    eval_run = db.latest_run(conn, de.RUN_TYPE, snapshot_date=snapshot_date)
    sync_run = db.latest_run(conn, SYNC_RUN_TYPE, snapshot_date=snapshot_date)

    names = {m.email: m.display_name for m in analysis.members}
    titles = {i["work_item_id"]: i["title"] for i in analysis.items}
    alerts = [decorate_alert(a, names, titles) for a in stored]
    horizon_labels = dict(de.horizon_labels(cfg.thresholds.deadline_warning_days))
    items = item_rows(analysis, alerts, horizon_labels)

    # ---------------------------------------------------------------- team workload (chart + table twin)
    states_by_member: dict[str | None, dict[str, Counter[str]]] = defaultdict(lambda: defaultdict(Counter))
    for row in items:
        states_by_member[row["assigned_to_email"] or None][row["insight"]["state_category"]][row["state"]] += 1
    alerts_by_member: dict[str | None, list[dict[str, Any]]] = defaultdict(list)
    for a in alerts:
        alerts_by_member[a["member_email"]].append(a)
    totals = [len(m.item_ids) for m in analysis.members] + [len(analysis.unassigned_item_ids)]
    scale = max([*totals, 1])

    def workload_row(key: str, name: str, email: str | None, by_category: Mapping[str, int]) -> dict[str, Any]:
        total = sum(by_category.values())
        mine = alerts_by_member.get(email, [])
        segments = []
        for cat, label in de.STATE_CATEGORIES:
            n = by_category.get(cat, 0)
            if not n:
                continue
            states = ", ".join(f"{s} {c}" for s, c in sorted(states_by_member[email][cat].items()))
            segments.append({"key": cat, "label": label, "count": n,
                             "tip": f"{name} · {label}: {_plural(n, 'item')} ({states})"})
        return {
            "key": key, "display_name": name, "email": email, "total": total, "segments": segments,
            "width_pct": round(total / scale * 100, 2), "alerts": mine, "alert_count": len(mine),
            "alert_rank": max((a["rank"] for a in mine), default=0), "alert_phrase": _alert_phrase(mine),
            "high_count": sum(1 for a in mine if a["severity"] == de.SEVERITY_HIGH),
        }

    members = []
    for m in analysis.members:
        row = workload_row(m.email, m.display_name, m.email, m.by_category)
        row.update(
            role=m.role, source=m.source, teams=m.teams, by_category=m.by_category,
            newly_assigned=m.newly_assigned, no_longer_assigned=m.no_longer_assigned,
            state_changes=m.state_changes, remaining_burned=round(m.remaining_burned, 2),
            max_idle=m.max_idle_working_days,
        )
        members.append(row)
    workload = sorted(members, key=lambda r: (-r["total"], r["display_name"].casefold()))
    if analysis.unassigned_item_ids:
        unassigned = Counter(analysis.insights[w].state_category for w in analysis.unassigned_item_ids)
        workload.append(workload_row("unassigned", "Unassigned", None, unassigned) | {"unassigned": True})

    # ---------------------------------------------------------------- horizon, deltas, KPIs
    horizon_counts = Counter(r["insight"]["horizon"] for r in items)
    horizon_max = max([*horizon_counts.values(), 1])
    horizon = [
        {"key": k, "label": label, "count": horizon_counts.get(k, 0), "status": HORIZON_STATUS.get(k),
         "pct": round(horizon_counts.get(k, 0) / horizon_max * 100, 2)}
        for k, label in de.horizon_labels(cfg.thresholds.deadline_warning_days)
    ]
    delta = analysis.delta
    burned = sum(m.remaining_burned for m in analysis.members)
    added = sum(m.remaining_added for m in analysis.members)
    evaluated = eval_run is not None
    stale = bool(
        evaluated and sync_run
        and (eval_run["finished_at"], eval_run["id"]) < (sync_run["finished_at"], sync_run["id"])
    )
    roles = Counter(m.role for m in analysis.members)
    high = sum(1 for a in alerts if a["severity"] == de.SEVERITY_HIGH)
    stages = de.stage_summary(analysis.insights.values())
    late = sum(row[ms.LATE] for row in stages)
    at_risk = sum(row[ms.AT_RISK] for row in stages)
    late_parts = [f"{row['label']} {row[ms.LATE]}" for row in stages if row[ms.LATE]]
    kpis = [
        {"label": "Active work items", "value": len(items),
         "sub": (f"+{len(delta.new_items)} new · −{len(delta.removed_items)} closed or left since "
                 f"{delta.previous_snapshot_date}") if delta.previous_snapshot_date else "First snapshot"},
        {"label": "Team members", "value": len(members),
         "sub": (" · ".join(f"{n} {role}" for role, n in sorted(roles.items())) or "None discovered")
         + (f" · {len(analysis.inactive_members)} inactive hidden" if analysis.inactive_members else "")},
        {"label": "Drift alerts", "value": len(alerts) if evaluated or alerts else "–",
         "status": ("critical" if high else "warning") if alerts else None,
         "sub": _alert_phrase(alerts) if alerts else ("None" if evaluated else "Not evaluated yet")},
        {"label": "Late in a stage", "value": late, "status": "critical" if late else None,
         "sub": (" · ".join(late_parts) if late_parts else "None late") + f" · {at_risk} more at risk"},
        {"label": "No QA sign-off date", "value": horizon_counts.get(de.HZ_MISSING, 0),
         "status": "serious" if horizon_counts.get(de.HZ_MISSING) else None,
         "sub": "From the sheet, else ADO: " + ", ".join(f.rsplit(".", 1)[-1] for f in cfg.ado.target_date_fields)},
        {"label": "Unassigned", "value": len(analysis.unassigned_item_ids), "sub": "Active items with no owner"},
    ]

    def options(values: Iterable[str]) -> list[tuple[str, int]]:
        return sorted(Counter(values).items(), key=lambda kv: kv[0].casefold())

    assignees = sorted(
        {(r["assignee_key"], r["assigned_to_name"] or r["assigned_to_email"]) for r in items if r["assigned_to_email"]},
        key=lambda kv: kv[1].casefold(),
    )
    return {
        "kpis": kpis,
        "items": items,
        "members": sorted(members, key=lambda r: r["display_name"].casefold()),
        "workload": workload,
        "workload_scale": scale,
        "categories": de.STATE_CATEGORIES,
        "excluded_count": len(analysis.excluded_item_ids),
        "inactive_item_count": len(analysis.inactive_item_ids),
        "inactive_member_count": len(analysis.inactive_members),
        "horizon": horizon,
        "stages": [
            {**row, "cells": [
                {"status": status, "label": label, "count": row[status], "role": DRIFT_STATUS[status]}
                for status, label in ms.DRIFT_STATUSES if status != ms.DONE
            ]}
            for row in stages if row["stage"] != ms.STAGE_SIGNED_OFF or row["items"]
        ],
        "stage_totals": {"late": late, "at_risk": at_risk},
        "milestone_labels": ms.MILESTONES,
        "sheet": {
            "items": len(items),
            "dated": {key: sum(1 for r in items if r["insight"]["milestones"][i]["date"])
                      for i, key in enumerate(ms.MILESTONE_KEYS)},
            "signoff_from_sheet": sum(1 for r in items if r["target_date_field"] == db.MANUAL_TARGET_FIELD),
            "undated": sum(1 for r in items if not any(m["date"] for m in r["insight"]["milestones"])),
        },
        "alerts": alerts,
        "attention": alerts[:6],
        "delta": delta.to_dict(),
        "change_summary": {
            "transitions": len(delta.state_transitions), "new": len(delta.new_items),
            "removed": len(delta.removed_items), "reassigned": len(delta.reassignments),
            "burned": round(burned, 2), "added": round(added, 2),
        },
        "drift": {
            "evaluated": evaluated, "stale": stale,
            "evaluated_at": eval_run["finished_at"] if eval_run else None,
            "previous_snapshot_date": analysis.previous_snapshot_date,
            "wip_baseline_date": analysis.wip_baseline_date,
        },
        "filters": {
            "states": options(r["state"] for r in items),
            "types": options(r["work_item_type"] for r in items),
            "assignees": assignees,
            "has_unassigned": bool(analysis.unassigned_item_ids),
            "horizons": de.horizon_labels(cfg.thresholds.deadline_warning_days),
            "stages": [(key, label) for key, label in ms.STAGES
                       if key != ms.STAGE_SIGNED_OFF or any(r["insight"]["stage"] == key for r in items)],
            "drift": [(key, label) for key, label in ms.DRIFT_STATUSES
                      if key != ms.DONE or any(r["insight"]["stage_status"] == key for r in items)],
            "alerts": ALERT_FILTERS,
            "alert_types": sorted({(a["type"], a["type_label"]) for a in alerts}),
            "alert_members": sorted({(a["member_email"] or "unassigned", a["member_name"]) for a in alerts},
                                    key=lambda kv: kv[1].casefold()),
        },
        "thresholds": cfg.thresholds,
    }


# =========================================================================== standups (Phase 3)


def _standup_rows(
    conn: sqlite3.Connection, recs: Sequence[Mapping[str, Any]], cfg: AppConfig, snapshot_date: str | None
) -> list[dict[str, Any]]:
    names = {m["email"]: m["display_name"] for m in db.list_roster(conn, snapshot_date)} if snapshot_date else {}
    titles: dict[str, dict[int, str]] = {}
    inactive = db.inactive_members(conn)
    rows = []
    for r in sorted(recs, key=lambda r: (r["meeting_date"], r["meeting_started_at"] or "", r["id"]), reverse=True):
        if r["member_email"].lower() in inactive:  # marked inactive on the Overview tab: hidden, still stored
            continue
        snap = r["snapshot_date"]
        if snap not in titles:
            titles[snap] = {i["work_item_id"]: i["title"] for i in db.list_work_items(conn, snap)}
            for m in db.list_roster(conn, snap):
                names.setdefault(m["email"], m["display_name"])
        status, label = RECON_STATUS.get(r["status"], ("warning", r["status"]))
        ratio = r["off_board_ratio"]
        name = names.get(r["member_email"], r["member_email"])
        matched = [{"id": m["id"], "title": titles[snap].get(m["id"], ""),
                    "summary": mentions.update_text(m, titles[snap].get(m["id"], "")),
                    "llm_summary": m.get("summary", "")}
                   for m in r["matched_items"]]
        rows.append({
            "id": r["id"],
            "meeting_id": r["meeting_id"],
            "meeting_name": r["meeting_name"],
            "meeting_date": r["meeting_date"],
            "meeting_url": r["meeting_url"],
            "snapshot_date": snap,
            "member_email": r["member_email"],
            "member_key": r["member_email"].lower(),
            "member_name": name,
            "match_method": r["match_method"],
            "status_key": r["status"],
            "status": status,
            "status_label": label,
            "error": r["error"],
            "attempts": r["attempts"],
            "matched": matched,
            "unplanned": r["unplanned_work"],
            "blockers": r["blockers"],
            "dropped": r["dropped_item_ids"],
            "unmentioned": [{"id": wid, "title": titles[snap].get(wid, "")} for wid in r["unmentioned_item_ids"]],
            "ratio": ratio,
            "ratio_pct": round(ratio * 100) if ratio is not None else None,
            "ratio_over": ratio is not None and ratio >= cfg.thresholds.focus_drift_ratio,
            "llm": f"{r['llm_provider']} / {r['llm_model']}",
            "llm_mode": r["llm_mode"],
            "search": " ".join(
                [name, r["member_email"], r["meeting_name"], *r["unplanned_work"], *r["blockers"],
                 *(f"{m['id']} {m['title']} {m['summary']}" for m in matched)]
            ).lower(),
        })
    return rows


def _meeting_rows(
    conn: sqlite3.Connection, cfg: AppConfig, meetings: Sequence[Mapping[str, Any]],
    recs: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """One row per stored meeting: what was matched, what Circleback provided, and why nothing was reconciled."""
    by_meeting: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for r in recs:
        by_meeting[r["meeting_id"]].append(r)
    rosters: dict[str, list[dict[str, Any]]] = {}
    rows = []
    for m in meetings:
        diagnosis = rc.diagnose_meeting(conn, cfg, m, rosters)
        done = by_meeting.get(m["meeting_id"], [])
        failed = sum(1 for r in done if r["status"] == "failed")
        state = ("failed" if failed else "reconciled") if done else (diagnosis.reason or "pending")
        status, label, hint = MEETING_STATE[state]
        snapshot = diagnosis.snapshot_date
        rows.append({
            "meeting_id": m["meeting_id"],
            "meeting_date": m["meeting_date"],
            "meeting_name": m["name"],
            "meeting_url": m["url"],
            "state": state,
            "status": status,
            "status_label": label,
            "hint": hint,
            "members_reconciled": len(done) - failed,
            "members_failed": failed,
            "on_roster": sorted((mm.display_name for mm in diagnosis.participants.members.values()), key=str.casefold),
            "not_on_roster": diagnosis.participants.unmatched,
            "excluded": diagnosis.participants.excluded,
            "attendee_emails": [a["email"] for a in m["attendees"] if a.get("email")],
            "attendees": len(m["attendees"]),
            "has_notes": bool((m["notes"] or "").strip()),
            "action_items": len(m["action_items"]),
            "transcript_lines": len(m["transcript"]),
            "snapshot_date": snapshot,
            "snapshot_after_meeting": bool(snapshot and snapshot > m["meeting_date"]),
        })
    return rows


def standups_view(
    conn: sqlite3.Connection, cfg: AppConfig, *, today: date, snapshot_date: str | None,
    days: int = STANDUP_WINDOW_DAYS,
) -> dict[str, Any]:
    """Recent standup reconciliations for the Standups tab (newest first)."""
    window = max(days, cfg.circleback.lookback_days)
    since = (today - timedelta(days=window)).isoformat()
    recs = db.list_reconciliations(conn, since_date=since)
    rows = _standup_rows(conn, recs, cfg, snapshot_date)
    meetings = db.list_meetings(conn, since_date=since)
    meeting_rows = _meeting_rows(conn, cfg, meetings, recs)
    runs = db.recent_runs(conn, run_type=INGEST_RUN_TYPE, limit=1)
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:  # newest first: keep each member's latest successful standup
        if row["status_key"] == "success":
            latest.setdefault(row["member_email"], row)
    ratios = [r["ratio"] for r in latest.values() if r["ratio"] is not None]
    failed = sum(1 for r in rows if r["status_key"] == "failed")
    blockers = sum(len(r["blockers"]) for r in latest.values())
    kpis = [
        {"label": "Standups", "value": len(meetings), "sub": f"Last {window} days"},
        {"label": "Member updates", "value": len(rows) - failed, "sub": f"{len(latest)} members reconciled"},
        {"label": "Failed extractions", "value": failed, "status": "critical" if failed else None,
         "sub": "Retried on the next ingestion" if failed else "None"},
        {"label": "Open blockers", "value": blockers, "status": "warning" if blockers else None,
         "sub": "From each member's latest standup"},
        {"label": "Avg off-board effort", "value": f"{round(sum(ratios) / len(ratios) * 100)}%" if ratios else "–",
         "sub": f"Focus limit {round(cfg.thresholds.focus_drift_ratio * 100)}%"},
    ]
    return {
        "enabled": cfg.circleback.enabled,
        "mode": cfg.circleback.mode,
        "name_filter": cfg.circleback.meeting_name_filter,
        "window_days": window,
        "meeting_count": len(meetings),
        "meetings": meeting_rows,
        "unreconciled_meetings": sum(1 for m in meeting_rows if m["state"] not in ("reconciled", "failed")),
        "rows": rows,
        "kpis": kpis,
        "last_run": runs[0] if runs else None,
        "focus_pct": round(cfg.thresholds.focus_drift_ratio * 100),
        "filters": {
            "members": sorted({(r["member_key"], r["member_name"]) for r in rows}, key=lambda kv: kv[1].casefold()),
            "statuses": [(k, label) for k, (_, label) in RECON_STATUS.items()],
        },
    }


def standups_api(conn: sqlite3.Connection, cfg: AppConfig, *, today: date, days: int) -> dict[str, Any]:
    view = standups_view(conn, cfg, today=today, snapshot_date=db.latest_snapshot_date(conn), days=days)
    hidden = ("search", "member_key", "status", "status_label")
    return {
        "window_days": view["window_days"],
        "meeting_count": view["meeting_count"],
        "meetings": view["meetings"],
        "last_run": view["last_run"],
        "count": len(view["rows"]),
        "reconciliations": [{k: v for k, v in r.items() if k not in hidden} for r in view["rows"]],
    }


# =========================================================================== notifications (Phase 4)


def notifications_view(
    conn: sqlite3.Connection, cfg: AppConfig, governance: Mapping[str, Any], *, limit: int = NOTIFICATION_LIMIT
) -> dict[str, Any]:
    """The Notifications tab: mode and locks, Outlook readiness, schedule, and the audit trail."""
    snapshot = db.latest_snapshot_date(conn)
    names = {m["email"]: m["display_name"] for m in db.list_roster(conn, snapshot)} if snapshot else {}
    rows = []
    for n in db.list_notifications(conn, limit=limit):
        status, label = AUDIT_STATUS.get(n["status"], (None, n["status"]))
        when = datetime.fromisoformat(n["created_at"]).astimezone(cfg.tz)
        recipient = n["recipient_email"]
        name = names.get(recipient) or ("Lead digest" if n["notification_type"] == "lead_digest" else recipient)
        rows.append({
            **n,
            "when": when.strftime("%Y-%m-%d %H:%M"),
            "status_key": n["status"],
            "status": status,
            "status_label": label,
            "mode_label": AUDIT_MODE_LABELS.get(n["mode"], n["mode"]),
            "recipient_name": name,
            "search": " ".join([name, recipient, n["subject"], n["reason"] or "", *n["cc"]]).lower(),
        })
    counts = Counter(r["status_key"] for r in rows)
    runs = db.recent_runs(conn, run_type=NOTIFIER_RUN_TYPE, limit=1)
    mode = governance["mode"]
    kpis = [
        {"label": "Sent", "value": counts.get("sent", 0), "sub": "Only when all three locks hold"},
        {"label": "Drafts saved", "value": counts.get("drafted", 0), "sub": "In the sender's Drafts folder"},
        {"label": "Dry runs", "value": counts.get("dry_run", 0), "sub": "Previews; nothing left the server"},
        {"label": "Cooldown skips", "value": counts.get("skipped_cooldown", 0),
         "sub": f"Sends {cfg.thresholds.cooldown_hours_per_member:g}h · drafts "
                f"{cfg.lead_governance.notifier.draft_cooldown_hours:g}h"},
        {"label": "Blocked / failed", "value": counts.get("blocked", 0) + counts.get("failed", 0),
         "status": "critical" if counts.get("failed") else ("serious" if counts.get("blocked") else None),
         "sub": "See the reason column"},
    ]
    return {
        **governance,
        "mode_status": "critical" if mode["key"] == "leave_send" else ("warning" if mode["key"] == "leave_draft"
                                                                       else None),
        "rows": rows,
        "limit": limit,
        "kpis": kpis,
        "last_run": runs[0] if runs else None,
        "filters": {
            "statuses": [(k, AUDIT_STATUS[k][1]) for k in AUDIT_STATUS if counts.get(k)],
            "recipients": sorted({(r["recipient_email"], r["recipient_name"]) for r in rows},
                                 key=lambda kv: kv[1].casefold()),
        },
    }



def weekly_reports_view(conn: sqlite3.Connection, cfg: AppConfig, *, today: date) -> dict[str, Any]:
    """The Weekly reports tab: the member and week pickers and the team-at-a-glance grid."""
    weeks = wr.available_weeks(conn, today)
    # Early in the week, the lead is most likely writing up the week that just ended.
    default = weeks[1] if today.weekday() < 2 and len(weeks) > 1 else weeks[0]
    members = wr.list_members(conn, cfg)
    return {
        "members": members,
        "current": [m for m in members if m["current"]],
        "former": [m for m in members if not m["current"]],
        "weeks": [{"iso": w.iso, "label": w.label, "this_week": i == 0} for i, w in enumerate(weeks)],
        "default_week": default.iso,
        "overview": wr.team_overview(conn, cfg, today=today),
        "circleback_enabled": cfg.circleback.enabled,
    }
