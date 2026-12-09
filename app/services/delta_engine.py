"""Phase 2: daily progress deltas and the deterministic drift engine. No LLM is involved.

Everything here is plain Python over the daily ADO snapshots stored in SQLite:

* **Working-day calendar**: Mon–Fri minus ``thresholds.holidays``.
* **Deltas**: Day N against the previous snapshot (state transitions, remaining-work changes,
  new items, items that closed or left the area, reassignments, per-member newly assigned items).
* **Alerts**: stall, WIP inflation / scope creep and deadline risk. Deadline risk is stage-aware: an item's stage
  comes from its ADO state (``ms.StageMap``: ``ado.stage_states`` plus the stages picked on the dashboard) and each
  milestone still ahead (Dev complete, QA automation, QA sign-off) is checked against the lead's planned date, so
  the alert names the stage the item is drifting in.
* **Inactive members**: members the lead marked inactive on the dashboard are left out, with their work items, as
  if they were not on the board. Their stored snapshots are not changed.
* **Digest**: the Daily Lead Calibration Digest as JSON, Markdown and HTML.

The evaluation date is the snapshot date itself, so evaluating a stored snapshot is
reproducible. Re-evaluating keeps existing alert rows (and their ids) and drops alerts that no
longer apply.
"""

from __future__ import annotations

import logging
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

from jinja2 import Environment, FileSystemLoader, select_autoescape

from app import __version__, db
from app.config import AdoConfig, AppConfig
from app.services import milestones as ms
from app.services.sync_service import is_excluded, to_local_date

logger = logging.getLogger(__name__)

RUN_TYPE = "drift_eval"

ALERT_STALL = "stall"
ALERT_WIP = "wip_inflation"
ALERT_DEADLINE = "deadline_risk"
DETERMINISTIC_ALERT_TYPES = (ALERT_STALL, ALERT_WIP, ALERT_DEADLINE)
ALERT_TYPE_LABELS = {
    ALERT_STALL: "Stall",
    ALERT_WIP: "WIP inflation",
    ALERT_DEADLINE: "Deadline risk",
    "focus_deviation": "Focus deviation",
    "silent_slippage": "Silent slippage",
}
SEVERITY_HIGH, SEVERITY_MEDIUM, SEVERITY_LOW = "high", "medium", "low"
SEVERITY_RANK = {SEVERITY_HIGH: 3, SEVERITY_MEDIUM: 2, SEVERITY_LOW: 1}
SEVERITY_LABELS = {SEVERITY_HIGH: "High", SEVERITY_MEDIUM: "Medium", SEVERITY_LOW: "Low"}
_TYPE_ORDER = {ALERT_DEADLINE: 0, ALERT_STALL: 1, ALERT_WIP: 2, "silent_slippage": 3, "focus_deviation": 4}
# Alert types written by the Phase 3 standup reconciler; the digest includes them, this module never writes them.
STANDUP_ALERT_TYPES = ("focus_deviation", "silent_slippage")

CAT_NOT_STARTED, CAT_IN_PROGRESS, CAT_CLOSING = "not_started", "in_progress", "closing"
STATE_CATEGORIES: tuple[tuple[str, str], ...] = (
    (CAT_NOT_STARTED, "Not started / other"),
    (CAT_IN_PROGRESS, "In progress"),
    (CAT_CLOSING, "Closing"),
)

HZ_OVERDUE, HZ_DUE_SOON, HZ_NEAR, HZ_LATER, HZ_MISSING = "overdue", "due_soon", "next_2_weeks", "later", "missing"
NEAR_HORIZON_WORKING_DAYS = 10

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
_DIGEST_ENV = Environment(
    loader=FileSystemLoader(str(TEMPLATES_DIR)),
    autoescape=select_autoescape(["html"]),
    trim_blocks=True,
    lstrip_blocks=True,
)


class NoSnapshotError(Exception):
    """There is no successful ADO snapshot to evaluate (run an ADO sync first)."""


# =========================================================================== working-day calendar


class WorkingCalendar:
    """Working days are Monday to Friday, minus configured holidays."""

    def __init__(self, holidays: Iterable[date] = ()) -> None:
        self.holidays = frozenset(holidays)

    def is_working_day(self, day: date) -> bool:
        return day.weekday() < 5 and day not in self.holidays

    def working_days_between(self, start: date, end: date) -> int:
        """Working days in ``(start, end]``; negative when ``end`` is before ``start``."""
        if end < start:
            return -self.working_days_between(end, start)
        weeks, rest = divmod((end - start).days, 7)
        count = weeks * 5  # every full week holds exactly five weekdays
        day = start + timedelta(days=weeks * 7)
        for _ in range(rest):
            day += timedelta(days=1)
            if day.weekday() < 5:
                count += 1
        return count - sum(1 for h in self.holidays if start < h <= end and h.weekday() < 5)

    def shift(self, day: date, working_days: int) -> date:
        """The ``n``-th working day after ``day`` (or before it, for negative ``n``)."""
        step = 1 if working_days >= 0 else -1
        remaining = abs(working_days)
        while remaining:
            day += timedelta(days=step)
            if self.is_working_day(day):
                remaining -= 1
        return day


# =========================================================================== classification helpers


def _fold(values: Iterable[str]) -> set[str]:
    return {v.strip().casefold() for v in values}


def state_category(state: str, ado: AdoConfig) -> str:
    folded = state.strip().casefold()
    if folded in _fold(ado.closing_states):
        return CAT_CLOSING
    if folded in _fold(ado.committed_states):
        return CAT_IN_PROGRESS
    return CAT_NOT_STARTED


def near_horizon_limit(deadline_warning_days: int) -> int:
    """Upper bound (working days) of the 'due soon after the warning window' bucket."""
    return max(NEAR_HORIZON_WORKING_DAYS, deadline_warning_days + 5)


def horizon_labels(deadline_warning_days: int) -> list[tuple[str, str]]:
    """Exclusive, ordered target-date buckets and their labels."""
    near = near_horizon_limit(deadline_warning_days)
    return [
        (HZ_OVERDUE, "Overdue"),
        (HZ_DUE_SOON, "Due today" if deadline_warning_days == 0 else f"Due in 0–{deadline_warning_days} working days"),
        (HZ_NEAR, f"Due in {deadline_warning_days + 1}–{near} working days"),
        (HZ_LATER, f"Due in over {near} working days"),
        (HZ_MISSING, "No target date"),
    ]


def classify_horizon(
    target: date | None, today: date, calendar: WorkingCalendar, deadline_warning_days: int
) -> tuple[str, int | None]:
    """``(bucket, working days to target)``; the day count is negative when the target has passed."""
    if target is None:
        return HZ_MISSING, None
    if target < today:
        return HZ_OVERDUE, -calendar.working_days_between(target, today)
    left = calendar.working_days_between(today, target)
    if left <= deadline_warning_days:
        return HZ_DUE_SOON, left
    if left <= near_horizon_limit(deadline_warning_days):
        return HZ_NEAR, left
    return HZ_LATER, left


def _plural(n: int | float, word: str) -> str:
    return f"{n:g} {word}" if n == 1 else f"{n:g} {word}s"


def _hours(value: float | None) -> str:
    return "?" if value is None else f"{value:g}h"


# =========================================================================== result types


@dataclass(frozen=True)
class MilestoneCheck:
    """One planned milestone of a work item, checked against the snapshot date."""

    key: str
    label: str
    date: str | None
    source: str | None  # "Manual" (the lead's sheet), an ADO field name for QA sign-off, or None
    reached: bool  # from the ADO state (ms.StageMap)
    status: str  # ms.REACHED | ms.LATE | ms.AT_RISK | ms.ON_TRACK | ms.NO_DATE
    working_days: int | None  # to the date; negative once it has passed; None when reached or undated

    def to_dict(self) -> dict[str, Any]:
        return {"key": self.key, "label": self.label, "date": self.date, "source": self.source,
                "reached": self.reached, "status": self.status, "working_days": self.working_days}


def check_milestones(
    item: Mapping[str, Any], cfg: AppConfig, today: date, calendar: WorkingCalendar, stages: ms.StageMap
) -> tuple[str, str, tuple[MilestoneCheck, ...]]:
    """``(stage, drift status, checks)`` for one work item.

    The drift status is the worst of the milestones still ahead: late if a date has passed, at risk if one is
    within ``thresholds.deadline_warning_days``, on track if they are further away, no date if none has a date.
    """
    reached = ms.milestones_reached(item["state"], stages)
    dates = ms.planned_dates(item)
    checks = []
    for index, (key, label) in enumerate(ms.MILESTONES):
        day, source = dates[key]
        status, days = ms.NO_DATE, None
        if index < reached:
            status = ms.REACHED
        elif day is not None:
            bucket, days = classify_horizon(
                date.fromisoformat(day), today, calendar, cfg.thresholds.deadline_warning_days
            )
            status = {HZ_OVERDUE: ms.LATE, HZ_DUE_SOON: ms.AT_RISK}.get(bucket, ms.ON_TRACK)
        checks.append(MilestoneCheck(key, label, day, source, index < reached, status, days))
    ahead = [c.status for c in checks if not c.reached]
    worst = next((s for s in (ms.LATE, ms.AT_RISK, ms.ON_TRACK) if s in ahead), ms.NO_DATE)
    return ms.stage_for(reached), worst if ahead else ms.DONE, tuple(checks)


def _and(parts: Sequence[str]) -> str:
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]


def milestone_alert(
    item: Mapping[str, Any], stage: str, checks: Sequence[MilestoneCheck], deadline_warning_days: int
) -> tuple[str, str, dict[str, Any]] | None:
    """``(severity, summary, details)`` of the deadline-risk alert for an item, or None when nothing is due."""
    late = [c for c in checks if c.status == ms.LATE]
    soon = [c for c in checks if c.status == ms.AT_RISK]
    if not late and not soon:
        return None
    focus = (late or soon)[0]
    stage_label = ms.STAGE_LABELS[stage]
    days = focus.working_days or 0
    if focus.status == ms.LATE:
        head = f"Drifting in {stage_label}: {focus.label} was due {focus.date}"
        head += f", {_plural(-days, 'working day')} ago" if days else ""
        others = [f"{c.label} ({c.date})" for c in late[1:]]
        if others:
            head += f"; {_and(others)} {'has' if len(others) == 1 else 'have'} passed too"
    elif days == 0:
        head = f"At risk in {stage_label}: {focus.label} is due today, {focus.date}"
    else:
        head = f"At risk in {stage_label}: {focus.label} is due {focus.date}, in {_plural(days, 'working day')}"
    details = {
        "title": item["title"],
        "state": item["state"],
        "stage": stage,
        "stage_label": stage_label,
        "milestone": focus.key,
        "milestone_label": focus.label,
        "target_date": focus.date,
        "target_date_field": focus.source,
        "working_days_to_target": days,
        "overdue": focus.status == ms.LATE,
        "late_milestones": [c.key for c in late],
        "deadline_warning_days": deadline_warning_days,
    }
    severity = SEVERITY_HIGH if late else SEVERITY_MEDIUM
    return severity, f"{head}; still {item['state']}", details


def stage_summary(insights: Iterable[ItemInsight]) -> list[dict[str, Any]]:
    """Items per stage and drift status (one row per stage, in workflow order)."""
    counts: dict[str, Counter[str]] = defaultdict(Counter)
    for ins in insights:
        counts[ins.stage][ins.stage_status] += 1
    return [
        {"stage": key, "label": label, "items": sum(counts[key].values()),
         **{status: counts[key].get(status, 0) for status, _ in ms.DRIFT_STATUSES}}
        for key, label in ms.STAGES
    ]


@dataclass(frozen=True)
class ItemInsight:
    work_item_id: int
    state_category: str
    horizon: str
    working_days_to_target: int | None  # negative: working days overdue
    last_activity: str  # ISO date, lead time zone
    activity_source: str  # 'changed_date' | 'snapshot_diff' | 'first_seen'
    idle_working_days: int
    unchanged_snapshots: int  # consecutive snapshots (incl. today) with the same state and remaining work
    first_seen: str
    excluded: bool  # assignee matches ado.exclude_emails, so no alerts
    stage: str = ms.STAGE_DEV  # from the ADO state: dev | qa_automation | qa_signoff | signed_off
    stage_status: str = ms.NO_DATE  # late | at_risk | on_track | no_date | done
    milestones: tuple[MilestoneCheck, ...] = ()


@dataclass(frozen=True)
class DriftAlert:
    alert_type: str
    severity: str
    member_email: str | None
    work_item_id: int | None
    summary: str
    details: dict[str, Any]

    def to_row(self) -> dict[str, Any]:
        return {
            "alert_type": self.alert_type,
            "severity": self.severity,
            "member_email": self.member_email,
            "work_item_id": self.work_item_id,
            "summary": self.summary,
            "details": self.details,
        }


@dataclass
class MemberInsight:
    email: str
    display_name: str
    role: str
    source: str
    teams: list[str]
    item_ids: list[int] = field(default_factory=list)
    by_category: dict[str, int] = field(default_factory=dict)
    by_state: dict[str, int] = field(default_factory=dict)
    newly_assigned: list[int] = field(default_factory=list)
    no_longer_assigned: list[int] = field(default_factory=list)
    state_changes: int = 0
    remaining_burned: float = 0.0
    remaining_added: float = 0.0
    max_idle_working_days: int | None = None


@dataclass
class SnapshotDelta:
    previous_snapshot_date: str | None
    new_items: list[dict[str, Any]] = field(default_factory=list)
    removed_items: list[dict[str, Any]] = field(default_factory=list)  # closed, removed, or left the area
    state_transitions: list[dict[str, Any]] = field(default_factory=list)
    remaining_work_changes: list[dict[str, Any]] = field(default_factory=list)
    reassignments: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "previous_snapshot_date": self.previous_snapshot_date,
            "new_items": self.new_items,
            "removed_items": self.removed_items,
            "state_transitions": self.state_transitions,
            "remaining_work_changes": self.remaining_work_changes,
            "reassignments": self.reassignments,
        }


@dataclass
class DriftAnalysis:
    snapshot_date: str
    previous_snapshot_date: str | None
    wip_baseline_date: str | None
    items: list[dict[str, Any]]
    insights: dict[int, ItemInsight]
    roster: list[dict[str, Any]]
    members: list[MemberInsight]
    unassigned_item_ids: list[int]
    excluded_item_ids: list[int]
    delta: SnapshotDelta
    alerts: list[DriftAlert]
    inactive_item_ids: list[int] = field(default_factory=list)  # assigned to members marked inactive: left out
    inactive_members: list[str] = field(default_factory=list)  # emails of roster members marked inactive


@dataclass
class DriftSummary:
    run_id: int
    snapshot_date: str
    previous_snapshot_date: str | None
    wip_baseline_date: str | None
    alert_count: int
    alerts_by_type: dict[str, int]
    alerts_by_severity: dict[str, int]
    digest_date: str
    standup_alerts_in_digest: int = 0  # Phase 3 alerts read from the DB (owned by the standup pipeline)
    status: str = "success"

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "status": self.status,
            "snapshot_date": self.snapshot_date,
            "previous_snapshot_date": self.previous_snapshot_date,
            "wip_baseline_date": self.wip_baseline_date,
            "alert_count": self.alert_count,
            "alerts_by_type": self.alerts_by_type,
            "alerts_by_severity": self.alerts_by_severity,
            "digest_date": self.digest_date,
            "standup_alerts_in_digest": self.standup_alerts_in_digest,
        }


# =========================================================================== analysis


def _progress_key(row: Mapping[str, Any]) -> tuple[Any, Any]:
    return (row["state"], row["remaining_work"])


def _unchanged_run(
    rows: Sequence[Mapping[str, Any]], date_index: Mapping[str, int]
) -> tuple[int, str, bool]:
    """Walk back from the newest row while state and remaining work stay the same.

    Returns ``(snapshot count, first date of the run, change observed)``. The run also stops at a
    gap (the item was absent from an intermediate snapshot), where nothing was observed.
    """
    newest = rows[-1]
    count, start = 1, newest["snapshot_date"]
    for newer, older in zip(reversed(rows), list(reversed(rows))[1:], strict=False):
        if date_index[older["snapshot_date"]] != date_index[newer["snapshot_date"]] - 1:
            return count, start, False
        if _progress_key(older) != _progress_key(newest):
            return count, start, True
        count, start = count + 1, older["snapshot_date"]
    return count, start, False


def _item_ref(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": item["work_item_id"],
        "title": item["title"],
        "type": item["work_item_type"],
        "state": item["state"],
        "assignee_email": item["assigned_to_email"],
        "assignee_name": item["assigned_to_name"],
    }


def _pick_baseline(earlier: Sequence[str], target: date) -> str | None:
    """Latest snapshot on or before ``target``; while history is shorter, the earliest snapshot."""
    on_or_before = [d for d in earlier if d <= target.isoformat()]
    if on_or_before:
        return on_or_before[-1]
    return earlier[0] if earlier else None


def _group_by_assignee(items: Iterable[Mapping[str, Any]]) -> dict[str, list[Mapping[str, Any]]]:
    grouped: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for item in items:
        if item["assigned_to_email"]:
            grouped[item["assigned_to_email"]].append(item)
    return grouped


def compute_delta(
    previous_date: str | None,
    previous: Sequence[Mapping[str, Any]],
    current: Sequence[Mapping[str, Any]],
) -> SnapshotDelta:
    delta = SnapshotDelta(previous_snapshot_date=previous_date)
    if previous_date is None:
        return delta
    before = {i["work_item_id"]: i for i in previous}
    after = {i["work_item_id"]: i for i in current}
    for wid in sorted(after.keys() - before.keys()):
        delta.new_items.append(_item_ref(after[wid]))
    for wid in sorted(before.keys() - after.keys()):
        delta.removed_items.append(_item_ref(before[wid]))
    for wid in sorted(after.keys() & before.keys()):
        old, new = before[wid], after[wid]
        ref = _item_ref(new)
        if old["state"] != new["state"]:
            delta.state_transitions.append({**ref, "from_state": old["state"], "to_state": new["state"]})
        if old["remaining_work"] != new["remaining_work"]:
            change = None
            if old["remaining_work"] is not None and new["remaining_work"] is not None:
                change = round(new["remaining_work"] - old["remaining_work"], 2)
            delta.remaining_work_changes.append(
                {**ref, "from_remaining": old["remaining_work"], "to_remaining": new["remaining_work"],
                 "change": change}
            )
        if (old["assigned_to_email"] or None) != (new["assigned_to_email"] or None):
            delta.reassignments.append(
                {**ref, "from_email": old["assigned_to_email"], "from_name": old["assigned_to_name"]}
            )
    return delta


def analyze_snapshot(conn: sqlite3.Connection, cfg: AppConfig, snapshot_date: str) -> DriftAnalysis:
    """Deltas, per-item insights and alerts for one stored snapshot. Read-only."""
    dates = db.list_snapshot_dates(conn)
    if snapshot_date not in dates:
        raise NoSnapshotError(f"No successful ADO snapshot for {snapshot_date}; run an ADO sync first.")
    t = cfg.thresholds
    calendar = WorkingCalendar(t.holidays)
    today = date.fromisoformat(snapshot_date)
    date_index = {d: i for i, d in enumerate(dates)}
    earlier = [d for d in dates if d < snapshot_date]
    previous_date = earlier[-1] if earlier else None
    baseline_date = _pick_baseline(earlier, calendar.shift(today, -t.wip_lookback_working_days))

    inactive = db.inactive_members(conn)
    stages = ms.load_stage_map(conn, cfg)

    def active(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [i for i in rows if (i["assigned_to_email"] or "").lower() not in inactive]

    all_items = db.list_work_items(conn, snapshot_date)
    items = active(all_items)
    full_roster = db.list_roster(conn, snapshot_date)
    roster = [m for m in full_roster if m["email"].lower() not in inactive]
    previous = active(db.list_work_items(conn, previous_date)) if previous_date else []
    if baseline_date is None:
        baseline: list[dict[str, Any]] = []
    elif baseline_date == previous_date:
        baseline = previous
    else:
        baseline = active(db.list_work_items(conn, baseline_date))
    history = db.work_item_history(conn, snapshot_date)

    # ---------------------------------------------------------------- per-item insights
    insights: dict[int, ItemInsight] = {}
    for item in items:
        wid = item["work_item_id"]
        rows = history.get(wid) or [{**item, "snapshot_date": snapshot_date}]
        unchanged, run_start, observed = _unchanged_run(rows, date_index)
        changed = to_local_date(item["changed_date"], cfg.tz) if item["changed_date"] else None
        if changed is not None:  # ADO bumps System.ChangedDate on every edit: the precise last activity
            last_activity, source = min(changed, today), "changed_date"
        elif observed:
            last_activity, source = date.fromisoformat(run_start), "snapshot_diff"
        else:
            last_activity, source = date.fromisoformat(run_start), "first_seen"
        target = date.fromisoformat(item["target_date"]) if item["target_date"] else None
        horizon, to_target = classify_horizon(target, today, calendar, t.deadline_warning_days)
        stage, stage_status, checks = check_milestones(item, cfg, today, calendar, stages)
        email = item["assigned_to_email"]
        insights[wid] = ItemInsight(
            work_item_id=wid,
            state_category=state_category(item["state"], cfg.ado),
            horizon=horizon,
            working_days_to_target=to_target,
            last_activity=last_activity.isoformat(),
            activity_source=source,
            idle_working_days=max(0, calendar.working_days_between(last_activity, today)),
            unchanged_snapshots=unchanged,
            first_seen=rows[0]["snapshot_date"],
            excluded=bool(email) and is_excluded(email, cfg.ado.exclude_emails),
            stage=stage,
            stage_status=stage_status,
            milestones=checks,
        )

    # ---------------------------------------------------------------- alerts
    by_id = {i["work_item_id"]: i for i in items}
    committed = _fold(cfg.ado.committed_states)
    alerts: list[DriftAlert] = []
    stalled: set[int] = set()
    for item in items:
        wid = item["work_item_id"]
        ins = insights[wid]
        if ins.excluded:
            continue
        email = item["assigned_to_email"] or None
        state = item["state"]
        if state.strip().casefold() in committed and ins.idle_working_days >= t.stall_days_limit:
            stalled.add(wid)
            alerts.append(DriftAlert(
                alert_type=ALERT_STALL,
                severity=SEVERITY_HIGH if ins.idle_working_days >= 2 * t.stall_days_limit else SEVERITY_MEDIUM,
                member_email=email,
                work_item_id=wid,
                summary=(
                    f"No ADO activity for {_plural(ins.idle_working_days, 'working day')} "
                    f"(last change {ins.last_activity}); still {state}"
                    + (f", {_hours(item['remaining_work'])} remaining" if item["remaining_work"] is not None else "")
                ),
                details={
                    "title": item["title"],
                    "state": state,
                    "remaining_work": item["remaining_work"],
                    "idle_working_days": ins.idle_working_days,
                    "last_activity": ins.last_activity,
                    "activity_source": ins.activity_source,
                    "unchanged_snapshots": ins.unchanged_snapshots,
                    "stall_days_limit": t.stall_days_limit,
                },
            ))
        risk = milestone_alert(item, ins.stage, ins.milestones, t.deadline_warning_days)
        if risk is not None:
            severity, summary, details = risk
            alerts.append(DriftAlert(
                alert_type=ALERT_DEADLINE, severity=severity, member_email=email, work_item_id=wid,
                summary=summary, details=details,
            ))

    # ---------------------------------------------------------------- members and deltas
    delta = compute_delta(previous_date, previous, items)
    prev_by_id = {i["work_item_id"]: i for i in previous}
    base_by_id = {i["work_item_id"]: i for i in baseline}
    items_by_owner = _group_by_assignee(items)
    prev_by_owner = _group_by_assignee(previous)
    base_by_owner = _group_by_assignee(baseline)
    members: list[MemberInsight] = []
    for m in roster:
        email = m["email"]
        mi = MemberInsight(
            email=email, display_name=m["display_name"], role=m["role"], source=m["source"], teams=list(m["teams"])
        )
        mine = items_by_owner.get(email, [])
        mi.item_ids = [i["work_item_id"] for i in mine]
        mi.by_category = {key: 0 for key, _ in STATE_CATEGORIES}
        for i in mine:
            mi.by_category[insights[i["work_item_id"]].state_category] += 1
        mi.by_state = dict(sorted(Counter(i["state"] for i in mine).items()))
        idle = [insights[w].idle_working_days for w in mi.item_ids]
        mi.max_idle_working_days = max(idle) if idle else None
        if previous_date is not None:
            mi.newly_assigned = sorted(
                w for w in mi.item_ids if (prev_by_id.get(w) or {}).get("assigned_to_email") != email
            )
            mi.no_longer_assigned = sorted(
                p["work_item_id"] for p in prev_by_owner.get(email, [])
                if (by_id.get(p["work_item_id"]) or {}).get("assigned_to_email") != email
            )
            for w in mi.item_ids:
                old = prev_by_id.get(w)
                if old is None:
                    continue
                if old["state"] != by_id[w]["state"]:
                    mi.state_changes += 1
                if old["remaining_work"] is not None and by_id[w]["remaining_work"] is not None:
                    change = by_id[w]["remaining_work"] - old["remaining_work"]
                    if change < 0:
                        mi.remaining_burned += -change
                    else:
                        mi.remaining_added += change
        members.append(mi)

        # WIP inflation / scope creep against the lookback baseline.
        if baseline_date is None:
            continue
        held_before = {b["work_item_id"] for b in base_by_owner.get(email, [])}
        current = set(mi.item_ids)
        growth = len(current) - len(held_before)
        if growth < t.max_new_unplanned_items:
            continue
        existing = current & held_before
        stuck_stalled = sorted(existing & stalled)
        zero_progress = sorted(
            w for w in existing
            if (_progress_key(by_id[w]), by_id[w]["changed_date"])
            == (_progress_key(base_by_id[w]), base_by_id[w]["changed_date"])
        )
        stuck = sorted(set(stuck_stalled) | set(zero_progress))
        if not stuck:
            continue
        alerts.append(DriftAlert(
            alert_type=ALERT_WIP,
            severity=SEVERITY_HIGH if growth >= 2 * t.max_new_unplanned_items else SEVERITY_MEDIUM,
            member_email=email,
            work_item_id=None,
            summary=(
                f"Active items grew from {len(held_before)} to {len(current)} (+{growth}) since {baseline_date} "
                f"while {_plural(len(stuck), 'existing item')} made no progress"
            ),
            details={
                "baseline_date": baseline_date,
                "baseline_count": len(held_before),
                "current_count": len(current),
                "growth": growth,
                "new_item_ids": sorted(current - held_before),
                "stalled_item_ids": stuck_stalled,
                "zero_progress_item_ids": zero_progress,
                "max_new_unplanned_items": t.max_new_unplanned_items,
            },
        ))

    alerts.sort(key=lambda a: (
        -SEVERITY_RANK[a.severity], _TYPE_ORDER.get(a.alert_type, 9), a.member_email or "~", a.work_item_id or 0
    ))
    return DriftAnalysis(
        snapshot_date=snapshot_date,
        previous_snapshot_date=previous_date,
        wip_baseline_date=baseline_date,
        items=items,
        insights=insights,
        roster=roster,
        members=members,
        unassigned_item_ids=[i["work_item_id"] for i in items if not i["assigned_to_email"]],
        excluded_item_ids=[w for w, ins in insights.items() if ins.excluded],
        delta=delta,
        alerts=alerts,
        inactive_item_ids=sorted(i["work_item_id"] for i in all_items if i["work_item_id"] not in by_id),
        inactive_members=sorted(m["email"] for m in full_roster if m["email"].lower() in inactive),
    )


# =========================================================================== digest


def alert_dict(alert: DriftAlert | Mapping[str, Any], names: Mapping[str, str],
               titles: Mapping[int, str]) -> dict[str, Any]:
    row = alert.to_row() if isinstance(alert, DriftAlert) else dict(alert)
    email, wid = row.get("member_email"), row.get("work_item_id")
    return {
        "type": row["alert_type"],
        "type_label": ALERT_TYPE_LABELS.get(row["alert_type"], row["alert_type"]),
        "severity": row["severity"],
        "member_email": email,
        "member_name": names.get(email, email) if email else "Unassigned",
        "work_item_id": wid,
        "work_item_title": titles.get(wid) if wid else None,
        "summary": row["summary"],
        "details": row.get("details") or {},
    }


def _alert_sort_key(a: Mapping[str, Any]) -> tuple[Any, ...]:
    return (-SEVERITY_RANK[a["severity"]], _TYPE_ORDER.get(a["type"], 9), a["member_email"] or "~",
            a["work_item_id"] or 0)


def build_digest(
    analysis: DriftAnalysis,
    cfg: AppConfig,
    generated_at: str,
    standup_alerts: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """The Daily Lead Calibration Digest payload (JSON-serialisable).

    ``standup_alerts`` are the stored Phase 3 alerts for this snapshot (read, never written here).
    """
    names = {m.email: m.display_name for m in analysis.members}
    titles = {i["work_item_id"]: i["title"] for i in analysis.items}
    alerts = sorted(
        [alert_dict(a, names, titles) for a in analysis.alerts]
        + [alert_dict(a, names, titles) for a in standup_alerts],
        key=_alert_sort_key,
    )
    by_member: dict[str | None, list[dict[str, Any]]] = defaultdict(list)
    for a in alerts:
        by_member[a["member_email"]].append(a)

    def member_entry(m: MemberInsight) -> dict[str, Any]:
        return {
            "email": m.email,
            "display_name": m.display_name,
            "role": m.role,
            "active_items": len(m.item_ids),
            "by_category": m.by_category,
            "newly_assigned": m.newly_assigned,
            "no_longer_assigned": m.no_longer_assigned,
            "state_changes": m.state_changes,
            "remaining_burned": round(m.remaining_burned, 2),
            "remaining_added": round(m.remaining_added, 2),
            "max_idle_working_days": m.max_idle_working_days,
            "alerts": by_member.get(m.email, []),
        }

    members = sorted(
        (member_entry(m) for m in analysis.members),
        key=lambda e: (
            -max((SEVERITY_RANK[a["severity"]] for a in e["alerts"]), default=0),
            -len(e["alerts"]),
            e["display_name"].casefold(),
        ),
    )
    horizon = Counter(ins.horizon for ins in analysis.insights.values())
    stages = stage_summary(ins for ins in analysis.insights.values() if not ins.excluded)
    t = cfg.thresholds
    return {
        "digest_date": analysis.snapshot_date,
        "snapshot_date": analysis.snapshot_date,
        "previous_snapshot_date": analysis.previous_snapshot_date,
        "wip_baseline_date": analysis.wip_baseline_date,
        "generated_at": generated_at,
        "engine_version": __version__,
        "scope": {
            "lead": cfg.lead.display_name,
            "organization": cfg.ado.organization,
            "project": cfg.ado.project,
            "area_path": cfg.ado.area_path,
            "timezone": cfg.lead.timezone,
        },
        "thresholds": {
            "stall_days_limit": t.stall_days_limit,
            "max_new_unplanned_items": t.max_new_unplanned_items,
            "wip_lookback_working_days": t.wip_lookback_working_days,
            "deadline_warning_days": t.deadline_warning_days,
            "focus_drift_ratio": t.focus_drift_ratio,
            "silent_slippage_standups": t.silent_slippage_standups,
        },
        "uses_standups": bool(standup_alerts),
        "counts": {
            "members": len(analysis.members),
            "work_items": len(analysis.items),
            "alerts": len(alerts),
            "alerts_by_type": {k: v for k, v in Counter(a["type"] for a in alerts).most_common()},
            "alerts_by_severity": {
                s: n for s in (SEVERITY_HIGH, SEVERITY_MEDIUM, SEVERITY_LOW)
                if (n := sum(1 for a in alerts if a["severity"] == s))
            },
            "overdue": horizon.get(HZ_OVERDUE, 0),
            "due_soon": horizon.get(HZ_DUE_SOON, 0),
            "late": sum(row[ms.LATE] for row in stages),
            "at_risk": sum(row[ms.AT_RISK] for row in stages),
            "missing_target_dates": horizon.get(HZ_MISSING, 0),
            "unassigned_items": len(analysis.unassigned_item_ids),
        },
        "alerts": alerts,
        "stages": stages,
        "members": members,
        "unassigned_alerts": by_member.get(None, []),
        "missing_target_dates": [
            _item_ref(i) for i in analysis.items if not i["target_date"]
            and not analysis.insights[i["work_item_id"]].excluded
        ],
        "deltas": analysis.delta.to_dict(),
    }


_MD_SPECIAL = str.maketrans({c: f"\\{c}" for c in "\\`*_[]<>|#"})


def _md(text: Any) -> str:
    """Escape untrusted ADO text (titles, names) for Markdown; flatten line breaks."""
    return " ".join(str(text).split()).translate(_MD_SPECIAL)


def _md_item(ref: Mapping[str, Any]) -> str:
    return f"#{ref['id']} {_md(ref['title'])}"


def render_markdown(payload: Mapping[str, Any]) -> str:
    c, scope = payload["counts"], payload["scope"]
    sev = payload["counts"]["alerts_by_severity"]
    by_type = ", ".join(f"{n} {_inline_label(k)}" for k, n in c["alerts_by_type"].items())
    lines = [
        f"# Daily Lead Calibration Digest: {payload['digest_date']}",
        "",
        f"Area `{scope['area_path']}` in {_md(scope['organization'])}/{_md(scope['project'])} · "
        f"snapshot {payload['snapshot_date']}"
        + (f" (previous {payload['previous_snapshot_date']})" if payload["previous_snapshot_date"] else
           " (first snapshot)")
        + f" · generated {payload['generated_at']}",
        "",
        f"**{_plural(c['alerts'], 'alert')}**"
        + (f" ({', '.join(f'{n} {s}' for s, n in sev.items())}): {by_type}" if c["alerts"] else "")
        + f" · {_plural(c['work_items'], 'active item')} · {_plural(c['members'], 'member')} · "
        f"{c['overdue']} overdue · {_plural(c['missing_target_dates'], 'missing target date')} · "
        f"{c['unassigned_items']} unassigned",
        "",
    ]
    drift_line = stage_drift_line(payload)
    if drift_line:
        lines += [f"**Stage drift**: {drift_line}", ""]
    lines += [
        "## Needs attention",
        "",
    ]
    flagged = [m for m in payload["members"] if m["alerts"]]
    if not flagged and not payload["unassigned_alerts"]:
        lines += ["No drift alerts for this snapshot.", ""]
    for m in flagged:
        lines += [f"### {_md(m['display_name'])} ({m['role']}) · {_plural(m['active_items'], 'active item')}", ""]
        lines += [_md_alert(a) for a in m["alerts"]] + [""]
    if payload["unassigned_alerts"]:
        lines += ["### Unassigned items", ""] + [_md_alert(a) for a in payload["unassigned_alerts"]] + [""]

    d = payload["deltas"]
    if d["previous_snapshot_date"]:
        lines += [f"## Changes since {d['previous_snapshot_date']}", ""]
        changes = [
            *(f"- State: {_md_item(t)}: {_md(t['from_state'])} → {_md(t['to_state'])}" for t in d["state_transitions"]),
            *(
                f"- Remaining work: {_md_item(r)}: {_hours(r['from_remaining'])} → {_hours(r['to_remaining'])}"
                for r in d["remaining_work_changes"]
            ),
            *(f"- New: {_md_item(n)} ({_md(n['assignee_name'] or 'unassigned')})" for n in d["new_items"]),
            *(f"- Closed or left the area: {_md_item(r)}" for r in d["removed_items"]),
            *(
                f"- Reassigned: {_md_item(r)}: {_md(r['from_name'] or 'unassigned')} → "
                f"{_md(r['assignee_name'] or 'unassigned')}"
                for r in d["reassignments"]
            ),
        ]
        lines += (changes or ["No changes."]) + [""]

    if payload["missing_target_dates"]:
        lines += ["## Missing target dates", ""]
        lines += [
            f"- {_md_item(i)} ({_md(i['assignee_name'] or 'unassigned')}, {_md(i['state'])})"
            for i in payload["missing_target_dates"]
        ] + [""]

    lines += [
        "## Team at a glance",
        "",
        "| Member | Role | Active | In progress | Newly assigned | Alerts |",
        "|---|---|---:|---:|---:|---:|",
    ]
    lines += [
        f"| {_md(m['display_name'])} | {m['role']} | {m['active_items']} | {m['by_category'].get(CAT_IN_PROGRESS, 0)} "
        f"| {len(m['newly_assigned'])} | {len(m['alerts'])} |"
        for m in sorted(payload["members"], key=lambda e: e["display_name"].casefold())
    ]
    lines += ["", f"_{digest_provenance(payload)}_", ""]
    return "\n".join(lines)


def stage_drift_line(payload: Mapping[str, Any]) -> str:
    """'3 late (Dev 2 · QA automation 1) · 1 at risk', or '' when nothing is late or at risk."""
    c, stages = payload["counts"], payload.get("stages") or []
    parts = []
    if c.get("late"):
        parts.append(f"{c['late']} late (" + " · ".join(f"{r['label']} {r[ms.LATE]}" for r in stages if r[ms.LATE])
                     + ")")
    if c.get("at_risk"):
        parts.append(f"{c['at_risk']} at risk (" + " · ".join(f"{r['label']} {r[ms.AT_RISK]}" for r in stages
                                                               if r[ms.AT_RISK]) + ")")
    return " · ".join(parts)


def digest_provenance(payload: Mapping[str, Any]) -> str:
    if payload.get("uses_standups"):
        return ("Generated by the Delivery Governance Engine from Azure DevOps snapshots and Circleback standups. "
                "Board alerts are deterministic; focus-deviation and silent-slippage alerts cross-check "
                "LLM-extracted standup notes against ADO with deterministic rules.")
    return ("Generated by the Delivery Governance Engine from Azure DevOps snapshots. "
            "Deterministic rules only; no LLM was used.")


def _inline_label(alert_type: str) -> str:
    label = ALERT_TYPE_LABELS.get(alert_type, alert_type)
    return label if label.startswith("WIP") else label.lower()


def _md_alert(a: Mapping[str, Any]) -> str:
    item = f"#{a['work_item_id']} {_md(a['work_item_title'] or '')}: " if a["work_item_id"] else ""
    return f"- **{SEVERITY_LABELS[a['severity']]}** {a['type_label']} · {item}{_md(a['summary'])}"


def render_html(payload: Mapping[str, Any], cfg: AppConfig) -> str:
    template = _DIGEST_ENV.get_template("digest.html")
    return template.render(
        d=payload,
        type_labels=ALERT_TYPE_LABELS,
        severity_labels=SEVERITY_LABELS,
        workitem_url=workitem_base_url(cfg),
        in_progress=CAT_IN_PROGRESS,
        stage_drift=stage_drift_line(payload),
    )


def workitem_base_url(cfg: AppConfig) -> str:
    """Prefix for a work item's web URL; append the id."""
    return (
        f"{cfg.ado.base_url}/{quote(cfg.ado.organization, safe='')}/"
        f"{quote(cfg.ado.project, safe='')}/_workitems/edit/"
    )


# =========================================================================== orchestration


def evaluate_drift(
    cfg: AppConfig,
    db_path: str | Path,
    *,
    snapshot_date: str | None = None,
    now: datetime | None = None,
) -> DriftSummary:
    """Evaluate one snapshot (default: the latest), persist its alerts and digest, record the run."""
    generated_at = (now or datetime.now(UTC)).astimezone(UTC).isoformat(timespec="seconds")
    with db.session(db_path) as conn:
        target = snapshot_date or db.latest_snapshot_date(conn)
        if target is None or target not in db.list_snapshot_dates(conn):
            raise NoSnapshotError(
                "No successful ADO snapshot" + (f" for {target}" if target else "") + "; run an ADO sync first."
            )
        run_id = db.start_run(conn, RUN_TYPE, target, db.utc_now_iso())
    try:
        with db.session(db_path) as conn, db.transaction(conn):  # consistent reads + atomic writes
            analysis = analyze_snapshot(conn, cfg, target)
            standup = [a for a in db.list_drift_alerts(conn, target) if a["alert_type"] in STANDUP_ALERT_TYPES]
            payload = build_digest(analysis, cfg, generated_at, standup)
            db.upsert_drift_alerts(
                conn, target, [a.to_row() for a in analysis.alerts],
                alert_types=DETERMINISTIC_ALERT_TYPES, now=generated_at,
            )
            db.save_digest(
                conn, target, payload=payload, markdown=render_markdown(payload),
                html=render_html(payload, cfg), created_at=generated_at,
            )
            summary = DriftSummary(
                run_id=run_id,
                snapshot_date=target,
                previous_snapshot_date=analysis.previous_snapshot_date,
                wip_baseline_date=analysis.wip_baseline_date,
                alert_count=len(analysis.alerts),
                alerts_by_type=dict(Counter(a.alert_type for a in analysis.alerts).most_common()),
                alerts_by_severity={
                    s: n for s in (SEVERITY_HIGH, SEVERITY_MEDIUM, SEVERITY_LOW)
                    if (n := sum(1 for a in analysis.alerts if a.severity == s))
                },
                digest_date=target,
                standup_alerts_in_digest=len(standup),
            )
            db.finish_run(conn, run_id, status="success", finished_at=db.utc_now_iso(), summary=summary.to_dict())
    except Exception as exc:
        with db.session(db_path) as conn:
            db.finish_run(
                conn, run_id, status="failed", finished_at=db.utc_now_iso(), error=f"{type(exc).__name__}: {exc}"
            )
        logger.error("Drift evaluation failed for %s: %s", target, exc)
        raise
    logger.info(
        "Drift evaluated for %s: %d alert(s) %s (previous snapshot %s, WIP baseline %s)",
        target, summary.alert_count, summary.alerts_by_type, summary.previous_snapshot_date,
        summary.wip_baseline_date,
    )
    return summary
