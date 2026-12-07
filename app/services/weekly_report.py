"""Weekly member summaries: what one person did in one week, built from data already stored.

The only inputs are the daily ADO snapshots of the week (plus the last one before it, as the baseline) and
the standup extractions the reconciler stored for that member. Nothing calls the LLM or the network, so the
same database always gives the same report and any past week can be regenerated. The report is a draft
for the member to check before it goes into a team activity tracker: it says so in every format.

Board changes are dated by the daily sync that first saw them. Items that disappear from the active board
were closed or moved out of the area; snapshots cannot tell those apart, and the report says that too.
"""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from app import db
from app.config import AppConfig
from app.services import delta_engine as de
from app.services.reconciler import RosterMatcher
from app.services.sync_service import is_excluded

OVERVIEW_WEEKS = 4
MAX_PICKER_WEEKS = 26

# Item status for the week, from the member's point of view.
CLOSED, RESOLVED, PROGRESSED, REPORTED, REASSIGNED, IDLE = (
    "closed", "resolved", "progressed", "reported", "reassigned", "idle")
STATUS_LABELS = {
    CLOSED: "Closed or moved out",
    RESOLVED: "Resolved",
    PROGRESSED: "In progress",
    REPORTED: "Reported in standups",
    REASSIGNED: "Reassigned",
    IDLE: "No progress recorded",
}
COMPLETED_STATUSES = (CLOSED, RESOLVED)
WORKED_STATUSES = (CLOSED, RESOLVED, PROGRESSED, REPORTED)

# Activity rows (one per line in the activity tracker).
CAT_STANDUP, CAT_BOARD, CAT_UNPLANNED, CAT_BLOCKER, CAT_FOLLOW_UP = (
    "Standup update", "Board update", "Unplanned work", "Blocker", "Follow-up")
_CATEGORY_ORDER = {CAT_BOARD: 0, CAT_STANDUP: 1, CAT_UNPLANNED: 2, CAT_BLOCKER: 3, CAT_FOLLOW_UP: 4}
SOURCE_ADO, SOURCE_STANDUP = "Azure DevOps", "Standup notes"
ROW_COLUMNS = ("Date", "Day", "Member", "Work item", "Title", "Activity", "Category", "Source", "Hours logged (ADO)",
               "Status at week end")

DISCLAIMER = ("Generated automatically from Azure DevOps and standup notes, without human review. "
              "Please check it and correct anything that is missing or wrong before using it.")
LEFT_BOARD = "No longer on the active board (closed, or moved out of the area)"


class UnknownMemberError(LookupError):
    """The email is not on any stored roster or standup, or it is excluded by ``ado.exclude_emails``."""


class WeekError(ValueError):
    """The requested week is not a valid date or lies in the future."""


# =========================================================================== weeks


@dataclass(frozen=True)
class Week:
    """A Monday-to-Sunday week in the lead's time zone. Reports cover Monday to Friday plus any weekend data."""

    start: date

    @classmethod
    def containing(cls, day: date) -> Week:
        return cls(day - timedelta(days=day.weekday()))

    @classmethod
    def parse(cls, value: str | date | None, today: date) -> Week:
        if value is None or value == "":
            return cls.containing(today)
        try:
            day = value if isinstance(value, date) else date.fromisoformat(str(value))
        except ValueError as exc:
            raise WeekError(f"not a YYYY-MM-DD date: {value!r}") from exc
        week = cls.containing(day)
        if week.start > today:
            raise WeekError(f"the week of {week.start} has not started yet")
        return week

    @property
    def end(self) -> date:
        return self.start + timedelta(days=6)

    @property
    def friday(self) -> date:
        return self.start + timedelta(days=4)

    @property
    def iso(self) -> str:
        return self.start.isoformat()

    @property
    def label(self) -> str:
        return f"{short_day(self.start)} – {short_day(self.friday)} {self.friday.year}"

    def previous(self) -> Week:
        return Week(self.start - timedelta(days=7))

    def next(self) -> Week:
        return Week(self.start + timedelta(days=7))

    def to_dict(self) -> dict[str, Any]:
        return {"start": self.iso, "end": self.end.isoformat(), "friday": self.friday.isoformat(),
                "label": self.label}


def short_day(day: date) -> str:
    return f"{day.day} {day:%b}"


def day_label(day: str) -> str:
    d = date.fromisoformat(day)
    return f"{d:%a} {d.day} {d:%b}"


def available_weeks(conn: Any, today: date, limit: int = MAX_PICKER_WEEKS) -> list[Week]:
    """Weeks with possible data, newest first: from the week of the first sync or meeting to this week."""
    first = db.first_data_date(conn)
    current = Week.containing(today)
    if first is None:
        return [current]
    weeks, week = [], current
    oldest = Week.containing(date.fromisoformat(first))
    while week.start >= oldest.start and len(weeks) < limit:
        weeks.append(week)
        week = week.previous()
    return weeks


# =========================================================================== loading


@dataclass
class WeekData:
    """Everything a week's reports need, read in one short session (no writes)."""

    week: Week
    today: date
    baseline: str | None  # the last snapshot before Monday
    snapshots: list[str]  # snapshot days inside the week, oldest first
    rows: dict[int, dict[str, dict[str, Any]]]  # work item → snapshot day → row
    titles: dict[int, dict[str, Any]]
    recs: list[dict[str, Any]]
    meetings: list[dict[str, Any]]
    people: dict[str, dict[str, Any]]
    circleback_enabled: bool

    @property
    def dates(self) -> list[str]:
        return ([self.baseline] if self.baseline else []) + self.snapshots

    @property
    def in_progress(self) -> bool:
        return self.today <= self.week.end

    def name(self, email: str | None) -> str:
        if not email:
            return "Unassigned"
        return self.people.get(email.lower(), {}).get("display_name") or email


def load_week(conn: Any, cfg: AppConfig, week: Week, today: date) -> WeekData:
    start, end = week.iso, week.end.isoformat()
    snapshots = [d for d in db.list_snapshot_dates(conn) if start <= d <= end]
    baseline = db.snapshot_on_or_before(conn, (week.start - timedelta(days=1)).isoformat())
    dates = ([baseline] if baseline else []) + snapshots
    by_item = {wid: {r["snapshot_date"]: r for r in rows} for wid, rows in db.work_item_rows(conn, dates).items()}
    recs = db.list_reconciliations(conn, since_date=start, until_date=end)
    matched = {m["id"] for r in recs for m in r["matched_items"]}
    meetings = [m for m in db.list_meetings(conn, since_date=start) if m["meeting_date"] <= end]
    return WeekData(
        week=week, today=today, baseline=baseline, snapshots=snapshots, rows=by_item,
        titles=db.latest_item_titles(conn, sorted(matched | set(by_item))), recs=recs, meetings=meetings,
        people=db.member_directory(conn), circleback_enabled=cfg.circleback.enabled,
    )


def resolve_member(conn: Any, cfg: AppConfig, email: str) -> str:
    """The stored, lower-cased email of a known, non-excluded member, or :class:`UnknownMemberError`."""
    key = (email or "").strip().lower()
    if not key or is_excluded(key, cfg.ado.exclude_emails) or key not in db.member_directory(conn):
        raise UnknownMemberError(f"{email!r} is not a team member in the stored ADO snapshots or standups")
    return key


def list_members(conn: Any, cfg: AppConfig) -> list[dict[str, Any]]:
    """Everyone a report can be made for, current team first, then by name."""
    latest = db.latest_snapshot_date(conn)
    people = [
        {"email": email, "name": p["display_name"], "role": p["role"], "current": p["last_seen"] == latest}
        for email, p in db.member_directory(conn).items() if not is_excluded(email, cfg.ado.exclude_emails)
    ]
    return sorted(people, key=lambda p: (not p["current"], p["name"].casefold(), p["email"]))


# =========================================================================== per-member analysis


def _hours(value: float | None) -> str:
    return "?" if value is None else f"{value:g}h"


def _num(value: Any) -> float | None:
    return float(value) if isinstance(value, int | float) else None


@dataclass
class _Item:
    work_item_id: int
    title: str
    work_item_type: str
    status: str = IDLE
    state_start: str | None = None
    state_end: str | None = None
    remaining_start: float | None = None
    remaining_end: float | None = None
    hours_logged: float = 0.0
    target_date: str | None = None
    reassigned_to: str | None = None
    owned_at_end: bool = False
    board_changed: bool = False
    events: list[dict[str, Any]] = field(default_factory=list)  # {date, text, hours}
    updates: list[dict[str, Any]] = field(default_factory=list)  # {date, summary, meeting}

    @property
    def end_label(self) -> str:
        if self.status == CLOSED:
            return STATUS_LABELS[CLOSED]
        if self.status == REASSIGNED:
            return f"Reassigned to {self.reassigned_to}"
        return self.state_end or ""

    def to_dict(self, url: str) -> dict[str, Any]:
        return {
            "work_item_id": self.work_item_id, "title": self.title, "work_item_type": self.work_item_type,
            "url": url, "status": self.status, "status_label": STATUS_LABELS[self.status],
            "end_label": self.end_label, "state_start": self.state_start, "state_end": self.state_end,
            "remaining_start": self.remaining_start, "remaining_end": self.remaining_end,
            "hours_logged": self.hours_logged or None, "target_date": self.target_date,
            "reassigned_to": self.reassigned_to, "events": self.events, "updates": self.updates,
        }


def _changes(prev: Mapping[str, Any], cur: Mapping[str, Any]) -> tuple[list[str], float]:
    """Plain-language state and effort changes between two snapshot rows, plus hours newly logged."""
    parts: list[str] = []
    if prev["state"] != cur["state"]:
        parts.append(f"State {prev['state']} → {cur['state']}")
    rem_a, rem_b = _num(prev["remaining_work"]), _num(cur["remaining_work"])
    if rem_a != rem_b:
        parts.append(f"Remaining work {_hours(rem_a)} → {_hours(rem_b)}")
    done_a, done_b = _num(prev["completed_work"]), _num(cur["completed_work"])
    logged = 0.0
    if done_a != done_b:
        if done_b is not None and done_b > (done_a or 0.0):
            logged = done_b - (done_a or 0.0)
        parts.append(f"Completed work {_hours(done_a)} → {_hours(done_b)}")
    return parts, logged


def _analyse_item(data: WeekData, cfg: AppConfig, email: str, wid: int) -> _Item:
    rows = data.rows.get(wid, {})
    meta = data.titles.get(wid, {})
    latest = rows[max(rows)] if rows else meta
    item = _Item(wid, latest.get("title") or f"Work item {wid}", latest.get("work_item_type") or "")
    seq = [(d, rows.get(d)) for d in data.dates]
    owned_rows = [r for _, r in seq if r and (r["assigned_to_email"] or "").lower() == email]
    first = owned_rows[0] if owned_rows else next((r for _, r in seq if r), None)
    if first:
        item.state_start, item.remaining_start = first["state"], _num(first["remaining_work"])
    left = False
    for (_, prev), (day, cur) in zip(seq, seq[1:], strict=False):
        owned_prev = bool(prev) and (prev["assigned_to_email"] or "").lower() == email
        owned_cur = bool(cur) and (cur["assigned_to_email"] or "").lower() == email
        if not (owned_prev or owned_cur):
            continue
        texts: list[str] = []
        logged = 0.0
        if prev is None:
            texts.append(f"New on the board: {cur['state']}")
            left = False
        elif cur is None:
            texts.append(LEFT_BOARD)
            left = True
        else:
            if owned_cur and not owned_prev:
                texts.append(f"Assigned from {data.name(prev['assigned_to_email'])}")
            elif owned_prev and not owned_cur:
                texts.append(f"Reassigned to {data.name(cur['assigned_to_email'])}")
            changes, logged = _changes(prev, cur)
            texts += changes
            if changes:
                item.board_changed = True
        if texts:
            item.events.append({"date": day, "text": "; ".join(texts), "hours": logged or None})
            item.hours_logged += logged
    end_row = rows.get(data.snapshots[-1]) if data.snapshots else (rows.get(data.baseline) if data.baseline else None)
    if end_row:
        item.state_end, item.remaining_end = end_row["state"], _num(end_row["remaining_work"])
        item.target_date = end_row["target_date"]
        item.owned_at_end = (end_row["assigned_to_email"] or "").lower() == email
        if not item.owned_at_end and owned_rows:
            item.reassigned_to = data.name(end_row["assigned_to_email"])
    if left and end_row is None:
        item.status = CLOSED
    elif item.reassigned_to:
        item.status = REASSIGNED
    elif (item.owned_at_end and item.board_changed and item.state_start != item.state_end
          and de.state_category(item.state_end or "", cfg.ado) == de.CAT_CLOSING):
        item.status = RESOLVED
    elif item.board_changed:
        item.status = PROGRESSED
    return item


def _dedupe(entries: Iterable[tuple[str, str]]) -> list[dict[str, Any]]:
    """``[(day, text)]`` → ``[{text, dates}]`` merged case-insensitively, in first-seen order."""
    merged: dict[str, dict[str, Any]] = {}
    for day, text in entries:
        text = " ".join(str(text).split())
        if not text:
            continue
        entry = merged.setdefault(text.casefold(), {"text": text, "dates": []})
        if day not in entry["dates"]:
            entry["dates"].append(day)
    return list(merged.values())


def _follow_ups(data: WeekData, cfg: AppConfig, email: str) -> list[tuple[str, str]]:
    roster = [{"email": e, "display_name": p["display_name"]} for e, p in data.people.items()]
    matcher = RosterMatcher(roster, cfg.circleback.fuzzy_match_threshold, cfg.ado.exclude_emails)
    found = []
    for meeting in sorted(data.meetings, key=lambda m: (m["meeting_date"], m.get("started_at") or "")):
        for action in meeting.get("action_items") or []:
            who = (action.get("assignee_email") or "").lower()
            if not who and action.get("assignee_name"):
                match = matcher.match(name=action["assignee_name"])
                who = match.email if match else ""
            if who == email and action.get("title"):
                found.append((meeting["meeting_date"], action["title"]))
    return found


def summarise_member(data: WeekData, cfg: AppConfig, email: str, *, now: datetime | None = None) -> dict[str, Any]:
    """The weekly report of one member, as a JSON-ready dict (see :func:`render_text` / :func:`render_csv`)."""
    email = email.lower()
    member_recs = [r for r in data.recs if r["member_email"].lower() == email]
    ok_recs = [r for r in member_recs if r["status"] == "success"]
    wids = {wid for wid, rows in data.rows.items()
            if any((r["assigned_to_email"] or "").lower() == email for r in rows.values())}
    wids |= {m["id"] for r in ok_recs for m in r["matched_items"]}
    items = {wid: _analyse_item(data, cfg, email, wid) for wid in sorted(wids)}
    for rec in ok_recs:
        for m in rec["matched_items"]:
            items[m["id"]].updates.append({"date": rec["meeting_date"], "summary": (m.get("summary") or "").strip(),
                                           "meeting": rec["meeting_name"]})
    for item in items.values():
        if item.status == IDLE and item.updates:
            item.status = REPORTED
    unplanned = _dedupe((r["meeting_date"], t) for r in ok_recs for t in r["unplanned_work"])
    blockers = _dedupe((r["meeting_date"], t) for r in ok_recs for t in r["blockers"])
    follow_ups = _dedupe(_follow_ups(data, cfg, email))
    base_url = de.workitem_base_url(cfg)
    person = data.people.get(email, {})
    name = data.name(email)

    worked = [i for i in items.values() if i.status in WORKED_STATUSES or (i.status == REASSIGNED and (
        i.board_changed or i.updates))]
    rows = _activity_rows(name, items, unplanned, blockers, follow_ups)
    report = {
        "member": {"email": email, "name": name, "role": person.get("role") or "Member"},
        "week": data.week.to_dict(),
        "generated_at": (now or datetime.now(UTC)).astimezone(UTC).isoformat(timespec="seconds"),
        "disclaimer": DISCLAIMER,
        "sources": {
            "baseline_snapshot": data.baseline,
            "snapshots": data.snapshots,
            "standups": len({r["meeting_id"] for r in member_recs}),
            "standups_failed": sum(1 for r in member_recs if r["status"] != "success"),
            "circleback_enabled": data.circleback_enabled,
            "week_in_progress": data.in_progress,
            "data_until": (data.snapshots[-1] if data.snapshots else data.baseline),
        },
        "totals": {
            "items_worked": len(worked),
            "completed": sum(1 for i in items.values() if i.status in COMPLETED_STATUSES),
            "standups": len({r["meeting_id"] for r in ok_recs}),
            "hours_logged": round(sum(i.hours_logged for i in items.values()), 2),
            "unplanned": len(unplanned),
            "blockers": len(blockers),
            "follow_ups": len(follow_ups),
        },
        "items": [i.to_dict(f"{base_url}{i.work_item_id}") for i in _ordered(items.values())],
        "unplanned": unplanned,
        "blockers": blockers,
        "follow_ups": follow_ups,
        "rows": rows,
        "notes": _notes(data, member_recs),
    }
    return report


def _ordered(items: Iterable[_Item]) -> list[_Item]:
    rank = {CLOSED: 0, RESOLVED: 1, PROGRESSED: 2, REPORTED: 3, REASSIGNED: 4, IDLE: 5}
    return sorted(items, key=lambda i: (rank[i.status], i.work_item_id))


def _activity_rows(name: str, items: Mapping[int, _Item], unplanned: Sequence[Mapping[str, Any]],
                   blockers: Sequence[Mapping[str, Any]], follow_ups: Sequence[Mapping[str, Any]]) -> list[dict]:
    rows: list[dict[str, Any]] = []

    def add(day: str, item: _Item | None, activity: str, category: str, source: str, hours: float | None = None):
        rows.append({
            "date": day, "day": date.fromisoformat(day).strftime("%a"), "member": name,
            "work_item_id": item.work_item_id if item else None, "title": item.title if item else "",
            "activity": activity, "category": category, "source": source, "hours": hours,
            "status": item.end_label if item else "",
        })

    for item in items.values():
        for event in item.events:
            add(event["date"], item, event["text"], CAT_BOARD, SOURCE_ADO, event["hours"])
        for update in item.updates:
            add(update["date"], item, update["summary"] or "Mentioned in the standup", CAT_STANDUP, SOURCE_STANDUP)
    for category, entries in ((CAT_UNPLANNED, unplanned), (CAT_BLOCKER, blockers), (CAT_FOLLOW_UP, follow_ups)):
        for entry in entries:
            for day in entry["dates"]:
                add(day, None, entry["text"], category, SOURCE_STANDUP)
    rows.sort(key=lambda r: (r["date"], _CATEGORY_ORDER[r["category"]], r["work_item_id"] or 0))
    return rows


def _notes(data: WeekData, member_recs: Sequence[Mapping[str, Any]]) -> list[str]:
    notes = []
    if data.in_progress:
        until = data.snapshots[-1] if data.snapshots else None
        notes.append(f"This week is still in progress: board data up to {until}." if until
                     else "This week is still in progress and has no ADO sync yet.")
    elif not data.snapshots:
        notes.append("No ADO sync ran this week, so board changes are unknown.")
    if data.snapshots and not data.baseline:
        notes.append(f"There is no sync before this week, so changes before {data.snapshots[0]} are not visible.")
    if not data.circleback_enabled and not member_recs:
        notes.append("Circleback is off, so this report uses Azure DevOps only.")
    failed = sum(1 for r in member_recs if r["status"] != "success")
    if failed:
        notes.append(f"{failed} standup(s) could not be read by the LLM and are missing here.")
    notes.append("Board changes are dated by the daily ADO sync that first saw them. Standup lines are the "
                 "LLM's summary of what was said, not a transcript.")
    return notes


def build_weekly_report(conn: Any, cfg: AppConfig, member: str, week: Week, *, today: date,
                        now: datetime | None = None) -> dict[str, Any]:
    email = resolve_member(conn, cfg, member)
    return summarise_member(load_week(conn, cfg, week, today), cfg, email, now=now)


# =========================================================================== team overview


def team_overview(conn: Any, cfg: AppConfig, *, today: date, weeks: int = OVERVIEW_WEEKS) -> dict[str, Any]:
    """Per member and week: items worked, completed, standups and blockers (oldest week first)."""
    span = list(reversed(available_weeks(conn, today, limit=weeks)))
    members = list_members(conn, cfg)
    loaded = [load_week(conn, cfg, w, today) for w in span]
    rows = []
    for person in members:
        cells = []
        for data in loaded:
            totals = summarise_member(data, cfg, person["email"])["totals"]
            cells.append({"week": data.week.iso, **totals,
                          "empty": not (totals["items_worked"] or totals["standups"] or totals["unplanned"])})
        if person["current"] or any(not c["empty"] for c in cells):
            rows.append({**person, "cells": cells})
    return {"weeks": [w.to_dict() for w in span], "members": rows}


# =========================================================================== output formats

_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def excel_safe(value: Any) -> Any:
    """Keep spreadsheet apps from running text as a formula (CSV / formula injection); numbers pass through."""
    if value is None:
        return ""
    if isinstance(value, int | float):
        return f"{value:g}"
    text = " ".join(str(value).split())  # one line per cell: no tabs or newlines inside
    return f"'{text}" if text.startswith(_FORMULA_START) else text


def table_rows(report: Mapping[str, Any]) -> list[list[Any]]:
    out = [list(ROW_COLUMNS)]
    for r in report["rows"]:
        out.append([excel_safe(v) for v in (
            r["date"], r["day"], r["member"], f"#{r['work_item_id']}" if r["work_item_id"] else "", r["title"],
            r["activity"], r["category"], r["source"], r["hours"], r["status"])])
    return out


def render_csv(report: Mapping[str, Any]) -> str:
    """UTF-8 CSV with a byte-order mark, so Excel shows non-ASCII names correctly."""
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\r\n").writerows(table_rows(report))
    return "﻿" + buffer.getvalue()


def render_tsv(report: Mapping[str, Any]) -> str:
    """Tab-separated rows for pasting straight into a spreadsheet."""
    return "\n".join("\t".join(str(c) for c in row) for row in table_rows(report)) + "\n"


def _item_line(item: Mapping[str, Any]) -> str:
    bits = []
    if item["state_start"] and item["state_end"] and item["state_start"] != item["state_end"]:
        bits.append(f"{item['state_start']} → {item['state_end']}")
    elif item["status"] == CLOSED:
        bits.append("closed or moved out of the area")
    elif item["state_end"]:
        bits.append(item["state_end"])
    if item["remaining_start"] != item["remaining_end"] and item["status"] != CLOSED:
        bits.append(f"remaining {_hours(item['remaining_start'])} → {_hours(item['remaining_end'])}")
    if item["hours_logged"]:
        bits.append(f"{item['hours_logged']:g}h logged")
    if item["reassigned_to"]:
        bits.append(f"reassigned to {item['reassigned_to']}")
    if item["status"] == IDLE and item["target_date"]:
        bits.append(f"target {item['target_date']}")
    kind = f" ({item['work_item_type']})" if item["work_item_type"] else ""
    return f"- #{item['work_item_id']} {item['title']}{kind}: {', '.join(bits)}"


def render_text(report: Mapping[str, Any]) -> str:
    """A plain-text version for an email body or a chat message."""
    m, w, t = report["member"], report["week"], report["totals"]
    lines = [
        f"Weekly summary: {m['name']} ({m['email']})",
        f"Week of {w['label']}",
        "",
        report["disclaimer"],
        "",
        f"At a glance: {t['items_worked']} work item(s) worked on, {t['completed']} completed, "
        f"{t['standups']} standup(s), {t['hours_logged']:g}h logged in ADO, {t['blockers']} blocker(s).",
    ]
    groups = [
        ("Completed", [i for i in report["items"] if i["status"] in COMPLETED_STATUSES]),
        ("Worked on", [i for i in report["items"] if i["status"] == PROGRESSED]),
        ("Reported in standups (no board change)", [i for i in report["items"] if i["status"] == REPORTED]),
        ("Handed over", [i for i in report["items"] if i["status"] == REASSIGNED]),
    ]
    for heading, items in groups:
        if not items:
            continue
        lines += ["", heading]
        for item in items:
            lines.append(_item_line(item))
            for update in item["updates"]:
                lines.append(f"    {day_label(update['date'])}: {update['summary'] or 'mentioned in the standup'}")
    for heading, entries in (("Unplanned work", report["unplanned"]), ("Blockers raised", report["blockers"]),
                             ("Follow-ups from standups", report["follow_ups"])):
        if entries:
            lines += ["", heading]
            lines += [f"- {', '.join(day_label(d) for d in e['dates'])}: {e['text']}" for e in entries]
    idle = [i for i in report["items"] if i["status"] == IDLE]
    if idle:
        lines += ["", "Still open, no progress recorded this week"]
        lines += [_item_line(i) for i in idle]
    if not report["rows"] and not idle:
        lines += ["", "Nothing was recorded for this week."]
    lines += ["", "Notes"] + [f"- {n}" for n in report["notes"]]
    return "\n".join(lines) + "\n"


def filename(report: Mapping[str, Any], extension: str) -> str:
    local = re.sub(r"[^a-z0-9._-]+", "-", report["member"]["email"].split("@")[0].lower()).strip("-") or "member"
    return f"weekly-summary-{local}-{report['week']['start']}.{extension}"
