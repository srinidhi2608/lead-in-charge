"""Weekly member summaries: what one person reported in the week's standups, built from data already stored.

The report starts from the standup extractions the reconciler stored for that member (Circleback notes, turned
into JSON by the LLM when the meeting was ingested): the work items they talked about, unplanned work, blockers,
and the action items assigned to them. Only those work items appear, and only after the mention check
(``app/services/mentions.py``) confirmed the meeting refers to them. Work assigned to the member that they did
not talk about is left out on purpose: this is their account of the week, not the board's.

The summary is short: one line per work item (its latest standup update and its ADO state at the end of the
week), then any blockers, unplanned work and follow-ups. An update is what the meeting itself says about the item
(``said``, found by the mention check), or the LLM's summary when that says more than the item's title; a line that
only repeats the title counts as a mention with no details. The day-by-day standup lines are kept for the activity
tracker rows (CSV and "Copy rows for Excel").

For each mentioned item the daily ADO snapshots add context: the state at the end of the week (resolved, open,
reassigned or off the board) and the hours logged on it. Nothing calls the LLM or the network, so the same
database always gives the same report and any past week can be regenerated. The report is a draft for the member
to check before it goes into a team activity tracker, and it says so in every format.
"""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from typing import Any

from app import db
from app.config import AppConfig
from app.services import delta_engine as de
from app.services import mentions
from app.services.reconciler import RosterMatcher
from app.services.sync_service import is_excluded

OVERVIEW_WEEKS = 4
MAX_PICKER_WEEKS = 26

# Where a mentioned work item stood on the ADO board at the end of the week.
RESOLVED, CLOSED, OPEN, REASSIGNED, NOT_ON_BOARD = "resolved", "closed", "open", "reassigned", "not_on_board"
STATUS_LABELS = {
    RESOLVED: "Resolved this week",
    CLOSED: "Closed or moved off the board",
    OPEN: "Open",
    REASSIGNED: "Reassigned",
    NOT_ON_BOARD: "Not in the ADO snapshots",
}
COMPLETED_STATUSES = (RESOLVED, CLOSED)

# Activity rows (one per line in the activity tracker), all from the member's standups.
CAT_UPDATE, CAT_UNPLANNED, CAT_BLOCKER, CAT_FOLLOW_UP = "Work item update", "Unplanned work", "Blocker", "Follow-up"
_CATEGORY_ORDER = {CAT_UPDATE: 0, CAT_UNPLANNED: 1, CAT_BLOCKER: 2, CAT_FOLLOW_UP: 3}
ROW_COLUMNS = ("Date", "Day", "Member", "Work item", "Title", "Update", "Category", "ADO state at week end")

DISCLAIMER = "Draft built automatically from standup notes and Azure DevOps: check it and correct it before using it."
MENTIONED = "Mentioned in the standup"
BRIEF_CHARS = 140
_SENTENCE_END = re.compile(r"(?<=[^\s.]{3}[.!?])\s+(?=[A-Z0-9#])")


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


def brief(text: str, limit: int = BRIEF_CHARS) -> str:
    """As many whole sentences of a standup line as fit in ``limit`` characters (at least the first, cut at a word
    boundary when it is longer)."""
    sentences = _SENTENCE_END.split(" ".join(str(text or "").split()))
    out = sentences[0]
    for sentence in sentences[1:]:
        if len(out) + 1 + len(sentence) > limit:
            break
        out += " " + sentence
    if len(out) <= limit:
        return out
    cut = out[: limit - 1].rsplit(" ", 1)[0].rstrip(",;:-–")
    return f"{cut}…"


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
    recs = db.list_reconciliations(conn, since_date=start, until_date=end)
    mentioned = {m["id"] for r in recs if r["status"] == "success" for m in r["matched_items"]}
    # Board rows only for items someone talked about: nothing else can appear in a report.
    by_item = {wid: {r["snapshot_date"]: r for r in rows}
               for wid, rows in db.work_item_rows(conn, dates).items() if wid in mentioned}
    meetings = [m for m in db.list_meetings(conn, since_date=start) if m["meeting_date"] <= end]
    return WeekData(
        week=week, today=today, baseline=baseline, snapshots=snapshots, rows=by_item,
        titles=db.latest_item_titles(conn, sorted(mentioned)), recs=recs, meetings=meetings,
        people=db.member_directory(conn), circleback_enabled=cfg.circleback.enabled,
    )


def resolve_member(conn: Any, cfg: AppConfig, email: str) -> str:
    """The stored, lower-cased email of a known, non-excluded member, or :class:`UnknownMemberError`."""
    key = (email or "").strip().lower()
    if not key or is_excluded(key, cfg.ado.exclude_emails) or key not in db.member_directory(conn):
        raise UnknownMemberError(f"{email!r} is not a team member in the stored ADO snapshots or standups")
    return key


def list_members(conn: Any, cfg: AppConfig, *, include_inactive: bool = False) -> list[dict[str, Any]]:
    """Everyone a report can be offered for, current team first, then by name.

    Members the lead marked inactive on the Overview tab are left out unless ``include_inactive``; a summary can
    still be built for them by email (CLI, API, a saved link).
    """
    latest = db.latest_snapshot_date(conn)
    inactive = db.inactive_members(conn)
    people = [
        {"email": email, "name": p["display_name"], "role": p["role"], "current": p["last_seen"] == latest,
         "active": email not in inactive}
        for email, p in db.member_directory(conn).items() if not is_excluded(email, cfg.ado.exclude_emails)
    ]
    return sorted((p for p in people if include_inactive or p["active"]),
                  key=lambda p: (not p["current"], p["name"].casefold(), p["email"]))


# =========================================================================== per-member analysis


def _num(value: Any) -> float | None:
    return float(value) if isinstance(value, int | float) else None


@dataclass
class _Item:
    work_item_id: int
    title: str
    work_item_type: str
    status: str = NOT_ON_BOARD
    state_start: str | None = None
    state_end: str | None = None
    hours_logged: float = 0.0
    reassigned_to: str | None = None
    updates: list[dict[str, Any]] = field(default_factory=list)  # {date, summary, meeting}

    @property
    def end_label(self) -> str:
        """The ADO state at the end of the week, in words (the last column of an activity row)."""
        if self.status == CLOSED:
            return STATUS_LABELS[CLOSED]
        if self.status == REASSIGNED:
            return f"Reassigned to {self.reassigned_to}"
        if self.status == NOT_ON_BOARD:
            return STATUS_LABELS[NOT_ON_BOARD]
        return self.state_end or ""

    @property
    def first_mentioned(self) -> str:
        return min((u["date"] for u in self.updates), default="")

    @property
    def latest(self) -> dict[str, Any] | None:
        """The most recent standup update that says something (else the most recent mention)."""
        said = [u for u in self.updates if u["summary"]]
        return (said or self.updates or [None])[-1]

    @property
    def board_brief(self) -> str:
        """Where the item stood in ADO at the end of the week, in a few words, with the hours logged."""
        if self.status == RESOLVED:
            text = f"{self.state_start} → {self.state_end}"
        elif self.status == CLOSED:
            text = "closed or off the board"
        elif self.status == REASSIGNED:
            text = f"reassigned to {self.reassigned_to}"
        elif self.status == NOT_ON_BOARD:
            text = "not in ADO"
        else:
            text = self.state_end or ""
        if self.hours_logged:
            text += f", {self.hours_logged:g}h"
        return text

    def to_dict(self, url: str) -> dict[str, Any]:
        return {
            "work_item_id": self.work_item_id, "title": self.title, "work_item_type": self.work_item_type,
            "url": url, "status": self.status, "status_label": STATUS_LABELS[self.status],
            "completed": self.status in COMPLETED_STATUSES, "end_label": self.end_label,
            "state_start": self.state_start, "state_end": self.state_end, "hours_logged": self.hours_logged or None,
            "reassigned_to": self.reassigned_to, "updates": self.updates, "board_brief": self.board_brief,
            "latest": {"date": latest["date"], "summary": brief(latest["summary"])} if (latest := self.latest)
            else None,
            "days": sorted({u["date"] for u in self.updates}),
        }


def _board_context(data: WeekData, cfg: AppConfig, email: str, item: _Item) -> None:
    """Fill in the item's ADO state at the start and end of the week, and the hours logged while it was theirs."""
    rows = data.rows.get(item.work_item_id, {})
    seq = [rows.get(d) for d in data.dates]
    present = [r for r in seq if r]
    if not present:
        return  # stays NOT_ON_BOARD

    def owned(row: Mapping[str, Any] | None) -> bool:
        return bool(row) and (row["assigned_to_email"] or "").lower() == email

    latest = present[-1]
    item.title = latest["title"] or item.title
    item.work_item_type = latest["work_item_type"] or item.work_item_type
    item.state_start = present[0]["state"]
    for prev, cur in pairwise(seq):
        if prev and cur and (owned(prev) or owned(cur)):
            done_a, done_b = _num(prev["completed_work"]), _num(cur["completed_work"])
            if done_b is not None and done_b > (done_a or 0.0):
                item.hours_logged += done_b - (done_a or 0.0)
    end_row = rows.get(data.snapshots[-1]) if data.snapshots else rows.get(data.baseline or "")
    if end_row is None:
        item.status = CLOSED  # it was on the board earlier in the week and is gone by the last sync
        return
    item.state_end = end_row["state"]
    if not owned(end_row) and any(owned(r) for r in present):
        item.status, item.reassigned_to = REASSIGNED, data.name(end_row["assigned_to_email"])
    elif (de.state_category(item.state_end or "", cfg.ado) == de.CAT_CLOSING
          and de.state_category(item.state_start or "", cfg.ado) != de.CAT_CLOSING):
        item.status = RESOLVED
    else:
        item.status = OPEN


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
    ok_recs = sorted((r for r in member_recs if r["status"] == "success"),
                     key=lambda r: (r["meeting_date"], r.get("meeting_started_at") or "", r["meeting_id"]))
    items: dict[int, _Item] = {}
    for rec in ok_recs:
        for m in rec["matched_items"]:
            wid = int(m["id"])
            if wid not in items:
                meta = data.titles.get(wid, {})
                items[wid] = _Item(wid, meta.get("title") or f"Work item {wid}", meta.get("work_item_type") or "")
            summary = mentions.update_text(m, items[wid].title)  # the meeting's words, never just the title
            seen = {(u["date"], u["summary"].casefold()) for u in items[wid].updates}
            if (rec["meeting_date"], summary.casefold()) not in seen:
                items[wid].updates.append({"date": rec["meeting_date"], "summary": summary,
                                           "meeting": rec["meeting_name"]})
    for item in items.values():
        _board_context(data, cfg, email, item)
    unplanned = _dedupe((r["meeting_date"], t) for r in ok_recs for t in r["unplanned_work"])
    blockers = _dedupe((r["meeting_date"], t) for r in ok_recs for t in r["blockers"])
    follow_ups = _dedupe(_follow_ups(data, cfg, email))
    base_url = de.workitem_base_url(cfg)
    person = data.people.get(email, {})
    name = data.name(email)
    ordered = _ordered(items.values())
    return {
        "member": {"email": email, "name": name, "role": person.get("role") or "Member"},
        "week": data.week.to_dict(),
        "generated_at": (now or datetime.now(UTC)).astimezone(UTC).isoformat(timespec="seconds"),
        "disclaimer": DISCLAIMER,
        "sources": {
            "standups": len({r["meeting_id"] for r in member_recs}),
            "standups_failed": len({r["meeting_id"] for r in member_recs if r["status"] != "success"}),
            "standup_dates": sorted({r["meeting_date"] for r in ok_recs}),
            "circleback_enabled": data.circleback_enabled,
            "week_in_progress": data.in_progress,
            "baseline_snapshot": data.baseline,
            "snapshots": data.snapshots,
        },
        "totals": {
            "items_mentioned": len(items),
            "completed": sum(1 for i in items.values() if i.status in COMPLETED_STATUSES),
            "standups": len({r["meeting_id"] for r in ok_recs}),
            "hours_logged": round(sum(i.hours_logged for i in items.values()), 2),
            "unplanned": len(unplanned),
            "blockers": len(blockers),
            "follow_ups": len(follow_ups),
        },
        "items": [i.to_dict(f"{base_url}{i.work_item_id}") for i in ordered],
        "unplanned": unplanned,
        "blockers": blockers,
        "follow_ups": follow_ups,
        "rows": _activity_rows(name, ordered, unplanned, blockers, follow_ups),
        "notes": _notes(data, name, member_recs, has_items=bool(items)),
    }


def _ordered(items: Iterable[_Item]) -> list[_Item]:
    """Completed items first, then the rest; each group in the order they were first mentioned."""
    return sorted(items, key=lambda i: (i.status not in COMPLETED_STATUSES, i.first_mentioned, i.work_item_id))


def _activity_rows(name: str, items: Sequence[_Item], unplanned: Sequence[Mapping[str, Any]],
                   blockers: Sequence[Mapping[str, Any]], follow_ups: Sequence[Mapping[str, Any]]) -> list[dict]:
    rows: list[dict[str, Any]] = []

    def add(day: str, item: _Item | None, activity: str, category: str) -> None:
        rows.append({
            "date": day, "day": date.fromisoformat(day).strftime("%a"), "member": name,
            "work_item_id": item.work_item_id if item else None, "title": item.title if item else "",
            "activity": activity, "category": category, "status": item.end_label if item else "",
        })

    for item in items:
        for update in item.updates:
            add(update["date"], item, update["summary"] or MENTIONED, CAT_UPDATE)
    for category, entries in ((CAT_UNPLANNED, unplanned), (CAT_BLOCKER, blockers), (CAT_FOLLOW_UP, follow_ups)):
        for entry in entries:
            for day in entry["dates"]:
                add(day, None, entry["text"], category)
    rows.sort(key=lambda r: (r["date"], _CATEGORY_ORDER[r["category"]], r["work_item_id"] or 0))
    return rows


def _notes(data: WeekData, name: str, member_recs: Sequence[Mapping[str, Any]], *, has_items: bool) -> list[str]:
    notes = []
    if not data.circleback_enabled and not member_recs:
        notes.append("Circleback is off. Weekly summaries are built from standup notes, so there is nothing to "
                     "show until standups are ingested.")
    elif not member_recs:
        notes.append(f"No standup notes were stored for {name} this week.")
    failed = len({r["meeting_id"] for r in member_recs if r["status"] != "success"})
    if failed:
        notes.append(f"{failed} standup(s) could not be read by the LLM and are missing here.")
    if data.in_progress:
        notes.append("This week is still in progress.")
    notes.append(f"Only work items {name} talked about in standups are listed; other work assigned to them in "
                 "Azure DevOps is left out.")
    if has_items:
        until = data.snapshots[-1] if data.snapshots else data.baseline
        notes.append(f"ADO states and hours are from the daily ADO sync (latest used: {until})." if until
                     else "No ADO sync is stored for this week, so ADO states are unknown.")
    notes.append(f"Updates are {name}'s own words from the standup notes about each item. Where the notes only "
                 "name an item, the LLM's summary of the meeting is used; where neither says more than the "
                 "title, the update is left blank.")
    return notes


def build_weekly_report(conn: Any, cfg: AppConfig, member: str, week: Week, *, today: date,
                        now: datetime | None = None) -> dict[str, Any]:
    email = resolve_member(conn, cfg, member)
    return summarise_member(load_week(conn, cfg, week, today), cfg, email, now=now)


# =========================================================================== team overview


def team_overview(conn: Any, cfg: AppConfig, *, today: date, weeks: int = OVERVIEW_WEEKS) -> dict[str, Any]:
    """Per member and week: items mentioned in standups, completed, standups and blockers (oldest week first)."""
    span = list(reversed(available_weeks(conn, today, limit=weeks)))
    members = list_members(conn, cfg)
    loaded = [load_week(conn, cfg, w, today) for w in span]
    rows = []
    for person in members:
        cells = []
        for data in loaded:
            totals = summarise_member(data, cfg, person["email"])["totals"]
            cells.append({"week": data.week.iso, **totals,
                          "empty": not (totals["standups"] or totals["items_mentioned"] or totals["follow_ups"])})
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
            r["activity"], r["category"], r["status"])])
    return out


def render_csv(report: Mapping[str, Any]) -> str:
    """UTF-8 CSV with a byte-order mark, so Excel shows non-ASCII names correctly."""
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\r\n").writerows(table_rows(report))
    return "﻿" + buffer.getvalue()


def render_tsv(report: Mapping[str, Any]) -> str:
    """Tab-separated rows for pasting straight into a spreadsheet."""
    return "\n".join("\t".join(str(c) for c in row) for row in table_rows(report)) + "\n"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def glance(report: Mapping[str, Any]) -> str:
    """The week in one line: items discussed, completed, hours and blockers."""
    t = report["totals"]
    parts = [f"{_plural(t['items_mentioned'], 'item')} discussed in {_plural(t['standups'], 'standup')}",
             f"{t['completed']} completed"]
    if t["hours_logged"]:
        parts.append(f"{t['hours_logged']:g}h logged in ADO")
    if t["blockers"]:
        parts.append(_plural(t["blockers"], "blocker"))
    return " · ".join(parts)


def caveats(report: Mapping[str, Any]) -> list[str]:
    """Only what changes how far the summary can be trusted (the full notes are on the page)."""
    src, out = report["sources"], []
    if src["standups_failed"]:
        out.append(f"{_plural(src['standups_failed'], 'standup')} could not be read and "
                   f"{'is' if src['standups_failed'] == 1 else 'are'} missing.")
    if src["week_in_progress"]:
        out.append("The week is still in progress.")
    if not src["standups"]:
        out.append("No standup notes were stored for this week." if src["circleback_enabled"]
                   else "Circleback is off, so there are no standup notes to summarise.")
    return out


def _item_line(item: Mapping[str, Any]) -> str:
    latest = item["latest"]
    said = f": {latest['summary']}" if latest and latest["summary"] else ""
    return f"- #{item['work_item_id']} {item['title']} ({item['board_brief']}){said}"


def render_text(report: Mapping[str, Any]) -> str:
    """A short plain-text summary for an email body or a chat message: one line per work item."""
    m, w = report["member"], report["week"]
    lines = [f"Weekly summary: {m['name']}, week of {w['label']}", report["disclaimer"], "", glance(report)]
    lines += caveats(report)
    for heading, items in (("Completed", [i for i in report["items"] if i["completed"]]),
                           ("In progress", [i for i in report["items"] if not i["completed"]])):
        if items:
            lines += ["", heading] + [_item_line(i) for i in items]
    extras = [(label, entries) for label, entries in (
        ("Blockers", report["blockers"]), ("Unplanned", report["unplanned"]), ("Follow-ups", report["follow_ups"]))
        if entries]
    if extras:
        lines.append("")
        lines += [f"{label}: {'; '.join(brief(e['text']) for e in entries)}" for label, entries in extras]
    if not report["items"] and not extras:
        lines += ["", "No standup updates were recorded for this week."]
    return "\n".join(lines) + "\n"


def filename(report: Mapping[str, Any], extension: str) -> str:
    local = re.sub(r"[^a-z0-9._-]+", "-", report["member"]["email"].split("@")[0].lower()).strip("-") or "member"
    return f"weekly-summary-{local}-{report['week']['start']}.{extension}"
