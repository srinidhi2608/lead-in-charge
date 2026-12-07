"""Target dates from a sheet: export the active work items as CSV, then read the lead's edited copy back.

ADO often has no target date on a work item. The lead downloads the latest snapshot's items as a short CSV
(ID, title, type, state, assignee, target date), fills in the Target date column in Excel, saves it as CSV and
uploads it. The dates are stored locally in ``manual_target_dates``. ``db.list_work_items`` applies them, so they
take precedence over ADO's own target-date fields everywhere the engine uses a target date: the dashboard, the
delivery horizon, deadline-risk alerts, the digest and check-ins. ADO itself is never changed.

An upload is all or nothing: if any row has a problem, nothing is saved and every problem is listed. For each row:

- a date that differs from ADO's sets or replaces the sheet date;
- the same date as ADO's, or an empty cell, removes the sheet date (ADO's own date, if any, applies again);
- an ID that was never synced is skipped and reported.

Only the ID and Target date columns are read. Excel re-saves dates in the computer's own format, so day-first,
month-first, ISO, month-name and serial-number dates are all accepted. Day-first versus month-first is decided
from the file (one date with a day above 12 settles it); when nothing in the file settles it, ``lead.date_order``
does.
"""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from app import db
from app.config import AppConfig
from app.services.weekly_report import excel_safe

RUN_TYPE = "target_dates"
EXPORT_COLUMNS = ("ID", "Title", "Type", "State", "Assigned to", "Target date")
MAX_UPLOAD_BYTES = 2 * 1024 * 1024
MAX_PROBLEMS = 50
MIN_YEAR, MAX_YEAR = 2000, 2099

_ID_HEADERS = {"id", "work item", "work item id", "workitem id", "work item #", "#"}
_DATE_HEADERS = {"target date", "targetdate", "target"}
_MONTHS = {name: i for i, names in enumerate((
    (), ("jan", "january"), ("feb", "february"), ("mar", "march"), ("apr", "april"), ("may",), ("jun", "june"),
    ("jul", "july"), ("aug", "august"), ("sep", "sept", "september"), ("oct", "october"), ("nov", "november"),
    ("dec", "december"),
)) for name in names}
_TIME_SUFFIX = re.compile(r"(?:[ T]\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?\s*(?:[AaPp][Mm])?)$")
_ISO = re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$")
_NUMERIC = re.compile(r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{2}|\d{4})$")
_DAY_MONTH_NAME = re.compile(r"^(\d{1,2})[-/ .]+([A-Za-z]{3,9})\.?[-/ .,]+(\d{2}|\d{4})$")
_MONTH_NAME_DAY = re.compile(r"^([A-Za-z]{3,9})\.?[-/ .]+(\d{1,2})(?:st|nd|rd|th)?,?[-/ .]+(\d{2}|\d{4})$")
_SERIAL = re.compile(r"^(\d{5})(?:\.0+)?$")
_EXCEL_EPOCH = date(1899, 12, 30)


class SheetError(ValueError):
    """The uploaded file cannot be used; ``problems`` lists every reason (nothing was saved)."""

    def __init__(self, message: str, problems: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.message = message
        self.problems = list(problems)

    def to_dict(self) -> dict[str, Any]:
        return {"message": self.message, "problems": self.problems}


# =========================================================================== export


def export_rows(conn: Any, snapshot_date: str) -> list[dict[str, Any]]:
    """The snapshot's work items, by assignee then ID, with the target date currently in effect."""
    items = db.list_work_items(conn, snapshot_date)
    items.sort(key=lambda i: (i["assigned_to_name"] is None, (i["assigned_to_name"] or "").casefold(),
                              i["work_item_id"]))
    return [{
        "work_item_id": i["work_item_id"], "title": i["title"], "work_item_type": i["work_item_type"],
        "state": i["state"], "assigned_to": i["assigned_to_name"] or "Unassigned", "target_date": i["target_date"],
        "target_date_source": "sheet" if i["target_date_field"] == db.MANUAL_TARGET_FIELD
        else ("ado" if i["target_date"] else None),
    } for i in items]


def render_export_csv(rows: Iterable[Mapping[str, Any]]) -> str:
    """UTF-8 CSV with a byte-order mark. Text cells are escaped so Excel never runs a title as a formula."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(EXPORT_COLUMNS)
    for r in rows:
        writer.writerow([r["work_item_id"], excel_safe(r["title"]), excel_safe(r["work_item_type"]),
                         excel_safe(r["state"]), excel_safe(r["assigned_to"]), r["target_date"] or ""])
    return "﻿" + buffer.getvalue()


def export_filename(snapshot_date: str) -> str:
    return f"target-dates-{snapshot_date}.csv"


# =========================================================================== reading dates


@dataclass(frozen=True)
class _Parsed:
    """A cell's date: ``value`` when certain; ``day_first`` / ``month_first`` when it depends on the order."""

    value: date | None = None
    day_first: date | None = None
    month_first: date | None = None
    vote: str | None = None  # "DMY" or "MDY" when only one order makes a valid date
    error: str | None = None


def _year(text: str) -> int:
    year = int(text)
    return year + 2000 if len(text) == 2 else year


def _make(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def parse_date(raw: str) -> _Parsed:
    """Read one Target date cell as Excel might have saved it."""
    text = raw.strip().lstrip("'").strip()
    text = _TIME_SUFFIX.sub("", text).strip()
    if m := _ISO.match(text):
        value = _make(int(m[1]), int(m[2]), int(m[3]))
        return _Parsed(value=value) if value else _Parsed(error="not a real date")
    if m := _NUMERIC.match(text):
        a, b, year = int(m[1]), int(m[2]), _year(m[3])
        dmy, mdy = _make(year, b, a), _make(year, a, b)
        if dmy and mdy:
            return _Parsed(value=dmy) if dmy == mdy else _Parsed(day_first=dmy, month_first=mdy)
        if dmy:
            return _Parsed(value=dmy, vote="DMY")
        if mdy:
            return _Parsed(value=mdy, vote="MDY")
        return _Parsed(error="not a real date")
    for pattern, day_group, month_group in ((_DAY_MONTH_NAME, 1, 2), (_MONTH_NAME_DAY, 2, 1)):
        if m := pattern.match(text):
            month = _MONTHS.get(m[month_group].lower())
            value = _make(_year(m[3]), month, int(m[day_group])) if month else None
            return _Parsed(value=value) if value else _Parsed(error="not a real date")
    if m := _SERIAL.match(text):  # a date cell Excel saved as its serial number
        return _Parsed(value=_EXCEL_EPOCH + timedelta(days=int(m[1])))
    return _Parsed(error="not a date (use YYYY-MM-DD, for example 2026-12-18)")


# =========================================================================== reading the file


@dataclass
class SheetRow:
    line: int
    work_item_id: int
    raw_date: str
    target_date: str | None = None


@dataclass
class Sheet:
    rows: list[SheetRow]
    date_order: str | None  # the order used for ambiguous dates, if the file had any
    date_order_reason: str | None


def _decode(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):  # Excel "Unicode Text"
        return data.decode("utf-16")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")  # Excel "CSV (Comma delimited)" on Windows


def _delimiter(text: str) -> str:
    header = next((line for line in text.splitlines() if line.strip()), "")
    counts = {d: header.count(d) for d in (",", ";", "\t")}
    return max(counts, key=lambda d: counts[d]) if any(counts.values()) else ","


def _header_key(cell: str) -> str:
    return " ".join(cell.strip().lstrip("﻿'").lower().replace("_", " ").split())


def _work_item_id(cell: str) -> int | None:
    text = cell.strip().lstrip("'").lstrip("#").strip()
    if re.fullmatch(r"\d{1,9}(?:\.0+)?", text):
        return int(float(text))
    return None


def read_sheet(data: bytes, *, default_order: str) -> Sheet:
    """Parse an uploaded sheet into ``(work item, target date)`` rows, or raise :class:`SheetError`."""
    if not data.strip():
        raise SheetError("The file is empty.")
    if data[:4] == b"PK\x03\x04":
        raise SheetError("This looks like an Excel workbook (.xlsx). In Excel use File > Save As > "
                         "CSV UTF-8 (Comma delimited) and upload the .csv file.")
    text = _decode(data)
    table = [row for row in csv.reader(io.StringIO(text, newline=""), delimiter=_delimiter(text))]
    start = next((i for i, row in enumerate(table) if any(c.strip() for c in row)), None)
    if start is None:
        raise SheetError("The file is empty.")
    header = [_header_key(c) for c in table[start]]
    id_col = next((i for i, h in enumerate(header) if h in _ID_HEADERS), None)
    date_col = next((i for i, h in enumerate(header) if h in _DATE_HEADERS), None)
    if id_col is None or date_col is None:
        raise SheetError("The first row must be the header, with an 'ID' column and a 'Target date' column "
                         "(download the sheet again to get the right columns).")

    problems: list[str] = []
    rows: list[SheetRow] = []
    parsed: dict[int, _Parsed] = {}
    seen: dict[int, SheetRow] = {}
    for offset, cells in enumerate(table[start + 1:], start=start + 2):
        if not any(c.strip() for c in cells):
            continue
        id_cell = cells[id_col] if id_col < len(cells) else ""
        raw = (cells[date_col] if date_col < len(cells) else "").strip()
        wid = _work_item_id(id_cell)
        if wid is None:
            problems.append(f"Row {offset}: {id_cell.strip()!r} is not a work item ID.")
            continue
        row = SheetRow(offset, wid, raw)
        if raw:
            parsed[offset] = parse_date(raw)
            if parsed[offset].error:
                problems.append(f"Row {offset} (#{wid}): {raw!r} is {parsed[offset].error}.")
        if wid in seen:
            if _header_key(seen[wid].raw_date) != _header_key(raw):
                problems.append(f"Row {offset}: #{wid} is also on row {seen[wid].line} with a different date.")
            continue
        seen[wid] = row
        rows.append(row)

    votes = {p.vote: line for line, p in parsed.items() if p.vote}
    order, reason = None, None
    if len(votes) > 1:
        problems.append(f"The file mixes day-first and month-first dates (row {votes['DMY']} is day-first, row "
                        f"{votes['MDY']} is month-first). Use one format, ideally YYYY-MM-DD.")
    elif any(p.day_first for p in parsed.values()):
        if votes:
            order = next(iter(votes))
            reason = f"detected from row {votes[order]}"
        else:
            order, reason = default_order, "from lead.date_order, as no date in the file settles it"
    for row in rows:
        p = parsed.get(row.line)
        if p is None or p.error:
            continue
        value = p.value or (p.day_first if order == "DMY" else p.month_first)
        if value is None:
            continue
        if not MIN_YEAR <= value.year <= MAX_YEAR:
            problems.append(f"Row {row.line} (#{row.work_item_id}): {row.raw_date!r} is outside "
                            f"{MIN_YEAR}–{MAX_YEAR}.")
            continue
        row.target_date = value.isoformat()
    if problems:
        shown = problems[:MAX_PROBLEMS]
        if len(problems) > MAX_PROBLEMS:
            shown.append(f"…and {len(problems) - MAX_PROBLEMS} more.")
        raise SheetError("Nothing was saved: fix these rows and upload the file again.", shown)
    return Sheet(rows=rows, date_order=order, date_order_reason=reason)


# =========================================================================== import


@dataclass
class ImportPlan:
    set: dict[int, str] = field(default_factory=dict)  # new sheet dates
    changed: dict[int, tuple[str, str]] = field(default_factory=dict)  # old → new sheet date
    cleared: dict[int, str] = field(default_factory=dict)  # sheet date removed (old value)
    unchanged: int = 0
    unknown: list[int] = field(default_factory=list)  # IDs never synced: skipped
    ado_kept: dict[int, str] = field(default_factory=dict)  # left empty, but ADO has its own date

    @property
    def changes(self) -> int:
        return len(self.set) + len(self.changed) + len(self.cleared)


def plan_import(conn: Any, sheet: Sheet) -> ImportPlan:
    ado = db.latest_ado_target_dates(conn, (r.work_item_id for r in sheet.rows))
    manual = {wid: m["target_date"] for wid, m in db.manual_target_dates(conn).items()}
    plan = ImportPlan()
    for row in sheet.rows:
        wid = row.work_item_id
        if wid not in ado:
            plan.unknown.append(wid)
            continue
        wanted = row.target_date if row.target_date and row.target_date != ado[wid] else None
        current = manual.get(wid)
        if wanted == current:
            plan.unchanged += 1
            if wanted is None and not row.target_date and ado[wid]:
                plan.ado_kept[wid] = ado[wid]
        elif wanted is None:
            plan.cleared[wid] = current
        elif current is None:
            plan.set[wid] = wanted
        else:
            plan.changed[wid] = (current, wanted)
    return plan


def import_sheet(cfg: AppConfig, db_path: str | Path, data: bytes, *, source: str, dry_run: bool = False,
                 now: datetime | None = None) -> dict[str, Any]:
    """Validate the whole file, then (unless ``dry_run``) save every change in one transaction."""
    if len(data) > MAX_UPLOAD_BYTES:
        raise SheetError(f"The file is larger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB.")
    sheet = read_sheet(data, default_order=cfg.lead.date_order)
    stamp = (now or datetime.now(UTC)).astimezone(UTC).isoformat(timespec="seconds")
    source = " ".join(source.split())[:200] or "upload"
    with db.session(db_path) as conn:
        plan = plan_import(conn, sheet)
        result = {
            "dry_run": dry_run,
            "rows": len(sheet.rows),
            "set": [{"id": wid, "target_date": d} for wid, d in sorted(plan.set.items())],
            "changed": [{"id": wid, "from": old, "to": new} for wid, (old, new) in sorted(plan.changed.items())],
            "cleared": [{"id": wid, "from": old} for wid, old in sorted(plan.cleared.items())],
            "unchanged": plan.unchanged,
            "unknown_ids": sorted(plan.unknown),
            "ado_kept": [{"id": wid, "target_date": d} for wid, d in sorted(plan.ado_kept.items())],
            "date_order": sheet.date_order,
            "date_order_reason": sheet.date_order_reason,
            "sheet_dates_total": None,
        }
        if not dry_run and plan.changes:
            with db.transaction(conn):
                run_id = db.start_run(conn, RUN_TYPE, db.latest_snapshot_date(conn), stamp)
                db.save_manual_target_dates(
                    conn, set_dates={**plan.set, **{wid: new for wid, (_, new) in plan.changed.items()}},
                    clear_ids=plan.cleared, source=source, now=stamp)
                db.finish_run(conn, run_id, status="success", finished_at=stamp, summary={
                    "source": source, "set": len(plan.set), "changed": len(plan.changed),
                    "cleared": len(plan.cleared), "unknown": len(plan.unknown)})
        result["sheet_dates_total"] = len(db.manual_target_dates(conn))
    return result


def describe(result: Mapping[str, Any]) -> str:
    """One line for the CLI and the dashboard."""
    verb = "Would save" if result["dry_run"] else "Saved"
    parts = [f"{verb}: {len(result['set'])} new, {len(result['changed'])} changed, "
             f"{len(result['cleared'])} removed sheet date(s); {result['unchanged']} unchanged"]
    if result["unknown_ids"]:
        parts.append(f"{len(result['unknown_ids'])} unknown ID(s) skipped: "
                     + ", ".join(f"#{i}" for i in result["unknown_ids"][:10]))
    if result["ado_kept"]:
        parts.append(f"{len(result['ado_kept'])} empty cell(s) keep ADO's own date")
    if result["date_order"]:
        parts.append(f"dates read as {'day-first' if result['date_order'] == 'DMY' else 'month-first'} "
                     f"({result['date_order_reason']})")
    return "; ".join(parts) + "."
