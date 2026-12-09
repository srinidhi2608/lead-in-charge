"""Milestone dates sheet: download the work items as CSV, fill in three dates in Excel, upload the edited file back.

The board (Monday 2026-12-07, lead time zone Asia/Kolkata) has four active items: #1 Alex, no ADO date and a
title that looks like a formula; #2 Alex, ADO target 2026-12-18; #3 Blair, no date; #4 unassigned. #9 was on the
Friday snapshot only (closed since), so it is known but no longer active. All four are Active, so all are in Dev.
"""

from __future__ import annotations

import csv
import io
import sqlite3
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import yaml

from app import cli, db
from app.config import AppConfig, parse_config
from app.services import target_dates as td
from app.services.delta_engine import evaluate_drift

from .test_phase2_drift import BLAIR, MON, put_snapshot, wi
from .test_phase3_circleback_llm import _app

FRI = "2026-12-04"
FORMULA = "=cmd|' /C calc'!A0"
HEADER = "ID,Title,Type,State,Assigned to,Dev complete,QA automation,QA sign-off\r\n"
OLD_HEADER = "ID,Title,Type,State,Assigned to,Target date\r\n"  # the single-date sheet: read as QA sign-off
ADO_FIELD = "Microsoft.VSTS.Scheduling.TargetDate"


@pytest.fixture
def cfg(config_dict: dict[str, Any]) -> AppConfig:
    return parse_config(config_dict)


@pytest.fixture
def board(db_path: Path) -> Path:
    put_snapshot(db_path, FRI, [wi(1, title=FORMULA), wi(9, title="Old item")])
    put_snapshot(db_path, MON, [
        wi(1, title=FORMULA), wi(2, target="2026-12-18", title="Refund API"), wi(3, email=BLAIR, title="Test plan"),
        wi(4, email=None, title="Spike"),
    ])
    return db_path


def row(wid: int | str, dev: str = "", auto: str = "", signoff: str = "") -> str:
    return f"{wid},,,,,{dev},{auto},{signoff}"


def sheet(*rows: str, header: str = HEADER) -> bytes:
    return (header + "".join(f"{r}\r\n" for r in rows)).encode("utf-8")


def run_import(board: Path, cfg: AppConfig, data: bytes, **kwargs: Any) -> dict[str, Any]:
    return td.import_sheet(cfg, board, data, source="team-dates.csv", **kwargs)


def effective(board: Path) -> dict[int, tuple[str | None, str | None, str | None, str | None]]:
    """``id → (dev complete, QA automation, QA sign-off, where QA sign-off came from)`` as the engine reads them."""
    with db.session(board) as conn:
        return {i["work_item_id"]: (i["dev_complete_date"], i["qa_automation_date"], i["target_date"],
                                    i["target_date_field"]) for i in db.list_work_items(conn, MON)}


def entry(wid: int, milestone: str, **values: str) -> dict[str, Any]:
    labels = {"dev_complete": "Dev complete", "qa_automation": "QA automation", "qa_signoff": "QA sign-off"}
    return {"id": wid, "milestone": milestone, "milestone_label": labels[milestone], **values}


# =========================================================================== download


def test_download_lists_the_latest_items_with_the_dates_in_effect(board: Path, cfg: AppConfig) -> None:
    with db.session(board) as conn:
        rows = td.export_rows(conn, cfg, MON)
    text = td.render_export_csv(rows)
    assert text.startswith("﻿" + HEADER)
    table = list(csv.reader(io.StringIO(text.lstrip("﻿"))))
    assert table[1:] == [  # by assignee, unassigned last; #9 is no longer active
        ["1", "'" + FORMULA, "Task", "Active", "Alex Alpha", "", "", ""],  # never run as a formula
        ["2", "Refund API", "Task", "Active", "Alex Alpha", "", "", "2026-12-18"],  # ADO's date as QA sign-off
        ["3", "Test plan", "Task", "Active", "Blair Bravo", "", "", ""],
        ["4", "Spike", "Task", "Active", "Unassigned", "", "", ""],
    ]
    assert [r["qa_signoff_source"] for r in rows] == [None, "ado", None, None]
    assert {r["stage"] for r in rows} == {"dev"}
    assert td.export_filename(MON) == "target-dates-2026-12-07.csv"


# =========================================================================== reading dates


@pytest.mark.parametrize(("raw", "expected"), [
    ("2026-12-18", date(2026, 12, 18)),
    ("2026/12/18", date(2026, 12, 18)),
    ("2026-12-18 00:00:00", date(2026, 12, 18)),
    ("18-12-2026", date(2026, 12, 18)),            # Excel, day first (en-IN, en-GB)
    ("12/18/2026", date(2026, 12, 18)),            # Excel, month first (en-US)
    ("18.12.26", date(2026, 12, 18)),              # two-digit year
    ("18/12/2026 12:00 AM", date(2026, 12, 18)),
    ("18-Dec-26", date(2026, 12, 18)),
    ("18 December 2026", date(2026, 12, 18)),
    ("Dec 18, 2026", date(2026, 12, 18)),
    ("'2026-12-18", date(2026, 12, 18)),
    ("46374", date(2026, 12, 18)),                 # a date cell saved as Excel's serial number
    ("05/05/2026", date(2026, 5, 5)),              # the same either way
])
def test_dates_as_excel_saves_them(raw: str, expected: date) -> None:
    assert td.parse_date(raw).value == expected


def test_day_first_or_month_first_is_decided_by_the_file_then_the_config() -> None:
    ambiguous = td.parse_date("03/04/2026")
    assert (ambiguous.value, ambiguous.day_first, ambiguous.month_first) == (
        None, date(2026, 4, 3), date(2026, 3, 4))
    assert td.parse_date("18/12/2026").vote == "DMY" and td.parse_date("12/18/2026").vote == "MDY"

    by_file = td.read_sheet(sheet(row(1, signoff="03/04/2026"), row(2, signoff="12/18/2026")), default_order="DMY")
    assert [r.dates["qa_signoff"] for r in by_file.rows] == ["2026-03-04", "2026-12-18"]
    assert (by_file.date_order, by_file.date_order_reason) == ("MDY", "detected from row 3")
    # A day above 12 in any column settles the order for every column.
    across = td.read_sheet(sheet(row(1, dev="18/12/2026", signoff="03/04/2027")), default_order="MDY")
    assert across.rows[0].dates == {"dev_complete": "2026-12-18", "qa_automation": None, "qa_signoff": "2027-04-03"}
    by_config = td.read_sheet(sheet(row(1, signoff="03/04/2026")), default_order="DMY")
    assert by_config.rows[0].dates["qa_signoff"] == "2026-04-03"
    assert by_config.date_order_reason.startswith("from lead.date_order")
    assert td.read_sheet(sheet(row(1, signoff="03/04/2026")), default_order="MDY").rows[0].dates["qa_signoff"] == (
        "2026-03-04")
    with pytest.raises(td.SheetError) as mixed:
        td.read_sheet(sheet(row(1, signoff="18/12/2026"), row(2, signoff="12/18/2026")), default_order="DMY")
    assert "mixes day-first and month-first" in mixed.value.problems[0]


def test_files_in_other_shapes_excel_produces(board: Path) -> None:
    semicolons = "ID;Title;Target date\r\n1;Caf\xe9;18/12/2026\r\n".encode("cp1252")  # European Excel, the old sheet
    old = td.read_sheet(semicolons, default_order="DMY")
    assert old.columns == ["qa_signoff"] and [(r.work_item_id, r.dates) for r in old.rows] == [
        (1, {"qa_signoff": "2026-12-18"})]
    unicode_text = "QA sign-off\tID\tDev complete\r\n2026-12-18\t#2\t2026-12-11\r\n".encode("utf-16")
    shuffled = td.read_sheet(unicode_text, default_order="DMY")  # Excel "Unicode Text", columns in another order
    assert shuffled.columns == ["dev_complete", "qa_signoff"]
    assert [(r.work_item_id, r.dates) for r in shuffled.rows] == [
        (2, {"dev_complete": "2026-12-11", "qa_signoff": "2026-12-18"})]
    padded = b"\r\n,,\r\n" + sheet(row("1.0", signoff="2026-12-18"), ",,,,,,,", row("'3"))  # blank rows first
    rows = td.read_sheet(padded, default_order="DMY").rows
    assert [(r.line, r.work_item_id, r.dates["qa_signoff"]) for r in rows] == [(4, 1, "2026-12-18"), (6, 3, None)]


def test_column_names_people_type() -> None:
    header = "Work item ID,Date of Dev Complete,QA Automation Date,QA Signoff (YYYY-MM-DD)\r\n"
    parsed = td.read_sheet((header + "5,2026-12-09,2026-12-11,2026-12-14\r\n").encode(), default_order="DMY")
    assert parsed.columns == ["dev_complete", "qa_automation", "qa_signoff"]
    assert parsed.rows[0].dates == {"dev_complete": "2026-12-09", "qa_automation": "2026-12-11",
                                    "qa_signoff": "2026-12-14"}
    with pytest.raises(td.SheetError) as twice:
        td.read_sheet(b"ID,QA sign-off,Target date\r\n5,2026-12-14,2026-12-14\r\n", default_order="DMY")
    assert twice.value.message == ("Two columns are read as the same milestone: QA sign-off ('QA sign-off' and "
                                   "'Target date'). Keep one of them and upload the file again.")


@pytest.mark.parametrize(("data", "fragment"), [
    (b"", "The file is empty."),
    (b"PK\x03\x04rest-of-a-zip", "Excel workbook (.xlsx)"),
    (b"Work,Due\r\n1,2026-12-18\r\n", "'ID' column and at least one of the 'Dev complete', 'QA automation' and"),
])
def test_unusable_files_are_explained(data: bytes, fragment: str) -> None:
    with pytest.raises(td.SheetError) as err:
        td.read_sheet(data, default_order="DMY")
    assert fragment in err.value.message


def test_every_bad_row_is_listed(board: Path) -> None:
    with pytest.raises(td.SheetError) as err:
        td.read_sheet(sheet(
            "abc,,,,,,,2026-12-18", row(1, dev="soon"), row(2, auto="31/02/2026"), row(3, signoff="1999-01-01"),
            row(4, signoff="2026-12-18"), row(4, signoff="2026-12-19"), row(4, signoff="2026-12-18"),
            row(5, dev="2026-12-20", auto="2026-12-18", signoff="2026-12-19"),
        ), default_order="DMY")
    assert err.value.message == "Nothing was saved: fix these rows and upload the file again."
    assert err.value.problems == [
        "Row 2: 'abc' is not a work item ID.",
        "Row 3 (#1, Dev complete): 'soon' is not a date (use YYYY-MM-DD, for example 2026-12-18).",
        "Row 4 (#2, QA automation): '31/02/2026' is not a real date.",
        "Row 7: #4 is also on row 6 with different dates.",
        "Row 5 (#3, QA sign-off): '1999-01-01' is outside 2000–2099.",
        "Row 9 (#5): Dev complete 2026-12-20 is after QA automation 2026-12-18; the dates must run Dev complete, "
        "QA automation, QA sign-off.",
    ]


# =========================================================================== import


def test_import_sets_changes_and_clears_each_milestone(board: Path, cfg: AppConfig) -> None:
    first = run_import(board, cfg, sheet(
        row(1, "2026-12-08", "2026-12-09", "2026-12-10"), row(2, signoff="2026-12-18"), row(3, auto="2026-12-21"),
        row(4), row(9, signoff="2026-12-31"), row(77, signoff="2026-12-31")))
    assert first["set"] == [
        entry(1, "dev_complete", target_date="2026-12-08"), entry(1, "qa_automation", target_date="2026-12-09"),
        entry(1, "qa_signoff", target_date="2026-12-10"), entry(3, "qa_automation", target_date="2026-12-21"),
        entry(9, "qa_signoff", target_date="2026-12-31"),
    ]  # #2's QA sign-off equals ADO's date: nothing to store
    assert (first["unchanged"], first["unknown_ids"], first["sheet_dates_total"]) == (10, [77], 5)
    assert effective(board) == {
        1: ("2026-12-08", "2026-12-09", "2026-12-10", "Manual"), 2: (None, None, "2026-12-18", ADO_FIELD),
        3: (None, "2026-12-21", None, None), 4: (None, None, None, None)}

    second = run_import(board, cfg, sheet(row(1, "", "2026-12-09", "2026-12-11"), row(2, signoff="2026-12-24"),
                                          row(3, auto="2026-12-22")))
    assert second["cleared"] == [entry(1, "dev_complete", **{"from": "2026-12-08"})]
    assert second["set"] == [entry(2, "qa_signoff", target_date="2026-12-24")]  # the sheet now overrides ADO's date
    assert second["changed"] == [entry(1, "qa_signoff", **{"from": "2026-12-10", "to": "2026-12-11"}),
                                 entry(3, "qa_automation", **{"from": "2026-12-21", "to": "2026-12-22"})]
    assert effective(board)[1] == (None, "2026-12-09", "2026-12-11", "Manual")

    # The old single-date sheet only touches QA sign-off; an empty cell goes back to ADO's own date.
    third = run_import(board, cfg, sheet("2,,,,,", "1,,,,,2026-12-11", header=OLD_HEADER))
    assert third["cleared"] == [entry(2, "qa_signoff", **{"from": "2026-12-24"})] and third["unchanged"] == 1
    assert "columns read: QA sign-off (Dev complete and QA automation left as they were)" in td.describe(third)
    assert effective(board)[2] == (None, None, "2026-12-18", ADO_FIELD)
    assert effective(board)[1] == (None, "2026-12-09", "2026-12-11", "Manual")
    kept = run_import(board, cfg, sheet(row(2)))
    assert kept["ado_kept"] == [{"id": 2, "target_date": "2026-12-18"}]
    assert "1 empty QA sign-off cell(s) keep ADO's own date" in td.describe(kept)
    with db.session(board) as conn:
        runs = db.recent_runs(conn, run_type=td.RUN_TYPE)
        snapshot_rows = {r["work_item_id"]: r["target_date"] for r in conn.execute(
            "SELECT work_item_id, target_date FROM work_item_snapshots WHERE snapshot_date = ?", (MON,))}
    assert len(runs) == 3 and runs[0]["summary"] == {"source": "team-dates.csv", "set": 0, "changed": 0,
                                                    "cleared": 1, "unknown": 0, "columns": ["QA sign-off"]}
    assert snapshot_rows == {1: None, 2: "2026-12-18", 3: None, 4: None}  # the ADO snapshot is never edited


def test_a_dry_run_or_a_bad_row_saves_nothing(board: Path, cfg: AppConfig) -> None:
    preview = run_import(board, cfg, sheet(row(1, dev="2026-12-09")), dry_run=True)
    assert preview["set"] == [entry(1, "dev_complete", target_date="2026-12-09")]
    assert td.describe(preview).startswith("Would save: 1 new")
    with pytest.raises(td.SheetError):
        run_import(board, cfg, sheet(row(1, dev="2026-12-09"), row(3, auto="someday")))
    with pytest.raises(td.SheetError):  # dates out of order
        run_import(board, cfg, sheet(row(1, dev="2026-12-09", signoff="2026-12-08")))
    assert effective(board)[1] == (None, None, None, None)
    with db.session(board) as conn:
        assert db.manual_milestone_dates(conn) == {} and db.recent_runs(conn, run_type=td.RUN_TYPE) == []


def test_an_unedited_round_trip_through_excel_changes_nothing(board: Path, cfg: AppConfig) -> None:
    run_import(board, cfg, sheet(row(1, dev="2026-12-08", signoff="2026-12-09")))
    with db.session(board) as conn:
        exported = td.render_export_csv(td.export_rows(conn, cfg, MON))
    # Excel (en-IN) re-saves the dates day-first: 2026-12-09 → 09-12-2026, 2026-12-18 → 18-12-2026.
    resaved = (exported.replace("2026-12-08", "08-12-2026").replace("2026-12-09", "09-12-2026")
               .replace("2026-12-18", "18-12-2026").encode("utf-8-sig"))
    result = run_import(board, cfg, resaved)
    assert (result["set"], result["changed"], result["cleared"], result["unchanged"]) == ([], [], [], 12)
    assert result["date_order"] == "DMY"
    assert td.describe(result).endswith("dates read as day-first (detected from row 3).")


def test_sheet_dates_drive_stage_drift_alerts(board: Path, cfg: AppConfig) -> None:
    run_import(board, cfg, sheet(row(1, dev="2026-12-04", signoff="2026-12-18"), row(3, dev="2026-12-09")))
    evaluate_drift(cfg, board)
    with db.session(board) as conn:
        risks = {a["work_item_id"]: a for a in db.list_drift_alerts(conn, MON) if a["alert_type"] == "deadline_risk"}
    assert {wid: a["severity"] for wid, a in risks.items()} == {1: "high", 3: "medium"}
    assert risks[1]["summary"] == "Drifting in Dev: Dev complete was due 2026-12-04, 1 working day ago; still Active"
    assert risks[3]["summary"] == "At risk in Dev: Dev complete is due 2026-12-09, in 2 working days; still Active"
    assert risks[1]["details"]["target_date_field"] == "Manual" and risks[1]["details"]["milestone"] == "dev_complete"


# =========================================================================== migration from the single-date sheet


def test_migration_moves_single_target_dates_to_qa_signoff(tmp_path: Path) -> None:
    path = tmp_path / "v6.db"
    conn = sqlite3.connect(path)
    for statements in db.MIGRATIONS[:6]:
        for statement in statements:
            conn.execute(statement)
    conn.execute("INSERT INTO manual_target_dates VALUES (12, '2026-12-18', 'dates.csv', '2026-12-07T10:00:00+00:00')")
    conn.execute("PRAGMA user_version = 6")
    conn.commit()
    conn.close()

    assert db.init_db(path) == db.LATEST_SCHEMA_VERSION >= 7
    with db.session(path) as conn:
        assert db.manual_milestone_dates(conn) == {12: {"qa_signoff": {
            "target_date": "2026-12-18", "source": "dates.csv", "updated_at": "2026-12-07T10:00:00+00:00"}}}
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "manual_target_dates" not in tables


# =========================================================================== HTTP and dashboard


def test_download_and_upload_routes(board: Path, cfg: AppConfig) -> None:
    with _app(cfg, board) as client:
        download = client.get("/api/work-items/target-dates")
        listing = client.get("/api/work-items/target-dates", params={"format": "json"}).json()
        upload = client.post("/api/work-items/target-dates",
                             content=sheet(row(1, signoff="2026-12-09"), row(77, signoff="2026-12-31")),
                             headers={"Content-Type": "text/csv", "X-File-Name": "dates%20(1).csv"})
        bad = client.post("/api/work-items/target-dates", content=sheet(row(2, signoff="next week")))
        big = client.post("/api/work-items/target-dates", content=b"x" * (td.MAX_UPLOAD_BYTES + 1))
        preview = client.post("/api/work-items/target-dates", params={"dry_run": "true"},
                              content=sheet(row(3, signoff="2026-12-21")))
        cross_site = client.post("/api/work-items/target-dates", content=sheet(row(3, signoff="2026-12-21")),
                                 headers={"Origin": "https://evil.example"})
    assert download.status_code == 200
    assert download.headers["content-disposition"] == 'attachment; filename="target-dates-2026-12-07.csv"'
    assert download.headers["content-type"].startswith("text/csv") and download.text.startswith("﻿ID,Title")
    assert listing["columns"] == list(td.EXPORT_COLUMNS) and len(listing["items"]) == 4
    assert listing["items"][0]["stage_label"] == "Dev"
    body = upload.json()
    assert upload.status_code == 200 and body["set"] == [entry(1, "qa_signoff", target_date="2026-12-09")]
    assert body["summary"].startswith("Saved: 1 new, 0 changed, 0 removed") and "#77" in body["summary"]
    assert body["drift"] == {"snapshot_date": MON, "alerts": 1}  # alerts were refreshed with the new date
    assert bad.status_code == 400 and bad.json()["detail"]["problems"] == [
        "Row 2 (#2, QA sign-off): 'next week' is not a date (use YYYY-MM-DD, for example 2026-12-18)."]
    assert big.status_code == 413
    assert preview.json()["dry_run"] is True and "drift" not in preview.json()
    assert cross_site.status_code == 403
    with db.session(board) as conn:
        assert db.manual_milestone_dates(conn)[1]["qa_signoff"]["source"] == "dates (1).csv"


def test_download_needs_a_snapshot(db_path: Path, cfg: AppConfig) -> None:
    with _app(cfg, db_path) as client:
        assert client.get("/api/work-items/target-dates").status_code == 409


def test_dashboard_offers_the_sheet_and_shows_the_three_dates(board: Path, cfg: AppConfig) -> None:
    run_import(board, cfg, sheet(row(1, dev="2026-12-08", signoff="2026-12-09")))
    with _app(cfg, board) as client:
        html = client.get("/").text
    flat = " ".join(html.split())
    assert "Milestone dates sheet" in html and 'href="/api/work-items/target-dates" download' in html
    assert 'id="sheet-upload"' in html and 'id="sheet-file"' in html
    assert ("Dated: Dev complete 1 · QA automation 0 · QA sign-off 2 (1 from the sheet, the rest from ADO) of 4 items "
            "· 2 with no date at all · last upload") in flat
    assert "(team-dates.csv: 2 new, 0 changed, 0 removed)" in flat
    for label in ("Dev complete", "QA automation", "QA sign-off"):
        assert f'data-type="text">{label}</button>' in html  # a sortable column per milestone
    assert f'2026-12-18 <span class="field" title="From ADO: {ADO_FIELD}">TargetDate</span>' in html
    assert "From the sheet, else ADO: TargetDate, DueDate, FinishDate" in html
    assert "innerHTML" not in html


# =========================================================================== CLI


def test_cli_export_and_import(board: Path, config_dict: dict, tmp_path: Path, capsys: pytest.CaptureFixture,
                               monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_path = tmp_path / "lead-config.yaml"
    cfg_path.write_text(yaml.safe_dump(config_dict), encoding="utf-8")
    base = ["--config", str(cfg_path), "--db", str(board)]

    out = tmp_path / "dates.csv"
    assert cli.main([*base, "export-target-dates", "--output", str(out)]) == 0
    assert "Wrote 4 work item(s) from the 2026-12-07 snapshot" in capsys.readouterr().out
    assert cli.main([*base, "export-target-dates"]) == 0
    assert capsys.readouterr().out.startswith("ID,Title,Type,State,Assigned to,Dev complete")  # no BOM on a terminal

    out.write_text(out.read_text(encoding="utf-8-sig").replace("Blair Bravo,,,",
                                                               "Blair Bravo,2026-12-14,2026-12-18,2026-12-21"),
                   encoding="utf-8")
    assert cli.main([*base, "import-target-dates", str(out), "--dry-run"]) == 0
    assert capsys.readouterr().out.startswith("Would save: 3 new")
    assert cli.main([*base, "import-target-dates", str(out)]) == 0
    printed = capsys.readouterr().out
    assert printed.startswith("Saved: 3 new, 0 changed, 0 removed") and "Drift re-evaluated for 2026-12-07" in printed

    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(sheet(row(3, signoff="tomorrow")))))
    assert cli.main([*base, "import-target-dates", "-"]) == 2
    err = capsys.readouterr().err
    assert "IMPORT FAILED: Nothing was saved" in err and "Row 2 (#3, QA sign-off): 'tomorrow' is not a date" in err
    assert cli.main([*base, "import-target-dates", str(tmp_path / "missing.csv")]) == 2
    assert effective(board)[3] == ("2026-12-14", "2026-12-18", "2026-12-21", "Manual")
