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
from typing import Any, Literal

from app import db
from app.config import AppConfig
from app.services import delta_engine as de
from app.services.sync_service import RUN_TYPE as SYNC_RUN_TYPE

# Status colour role (icon + label, never colour alone) for each severity and horizon bucket.
SEVERITY_STATUS = {de.SEVERITY_HIGH: "critical", de.SEVERITY_MEDIUM: "warning", de.SEVERITY_LOW: "warning"}
HORIZON_STATUS = {de.HZ_OVERDUE: "critical", de.HZ_DUE_SOON: "warning", de.HZ_MISSING: "serious"}
ALERT_FILTERS = (("any", "Any alert"), ("none", "No alerts"), (de.ALERT_STALL, "Stall"),
                 (de.ALERT_DEADLINE, "Deadline risk"))

SortKey = Literal["id", "title", "type", "state", "assignee", "remaining", "target", "idle", "alerts"]
SORT_KEYS = {
    "id": lambda r: r["work_item_id"],
    "title": lambda r: r["title"].casefold(),
    "type": lambda r: r["work_item_type"].casefold(),
    "state": lambda r: r["state"].casefold(),
    "assignee": lambda r: (r["assigned_to_name"] or "").casefold(),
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
    kpis = [
        {"label": "Active work items", "value": len(items),
         "sub": (f"+{len(delta.new_items)} new · −{len(delta.removed_items)} closed or left since "
                 f"{delta.previous_snapshot_date}") if delta.previous_snapshot_date else "First snapshot"},
        {"label": "Team members", "value": len(members),
         "sub": " · ".join(f"{n} {role}" for role, n in sorted(roles.items())) or "None discovered"},
        {"label": "Drift alerts", "value": len(alerts) if evaluated else "–",
         "status": ("critical" if high else "warning") if alerts else None,
         "sub": _alert_phrase(alerts) if alerts else ("None" if evaluated else "Not evaluated yet")},
        {"label": "Overdue", "value": horizon_counts.get(de.HZ_OVERDUE, 0),
         "status": "critical" if horizon_counts.get(de.HZ_OVERDUE) else None,
         "sub": f"{horizon_counts.get(de.HZ_DUE_SOON, 0)} more due within "
                f"{_plural(cfg.thresholds.deadline_warning_days, 'working day')}"},
        {"label": "Missing target date", "value": horizon_counts.get(de.HZ_MISSING, 0),
         "status": "serious" if horizon_counts.get(de.HZ_MISSING) else None,
         "sub": "Fields: " + ", ".join(f.rsplit(".", 1)[-1] for f in cfg.ado.target_date_fields)},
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
        "horizon": horizon,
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
            "alerts": ALERT_FILTERS,
            "alert_types": sorted({(a["type"], a["type_label"]) for a in alerts}),
            "alert_members": sorted({(a["member_email"] or "unassigned", a["member_name"]) for a in alerts},
                                    key=lambda kv: kv[1].casefold()),
        },
        "thresholds": cfg.thresholds,
    }
