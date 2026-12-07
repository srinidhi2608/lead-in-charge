"""Target dates sheet: download the work items as CSV, fill in dates in Excel, upload the edited file back.

The board (Monday 2026-12-07, lead time zone Asia/Kolkata) has four active items: #1 Alex, no ADO date and a
title that looks like a formula; #2 Alex, ADO target 2026-12-18; #3 Blair, no date; #4 unassigned. #9 was on the
Friday snapshot only (closed since), so it is known but no longer active.
"""

from __future__ import annotations

import csv
import io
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
HEADER = "ID,Title,Type,State,Assigned to,Target date\r\n"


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


def sheet(*rows: str, header: str = HEADER) -> bytes:
    return (header + "".join(f"{r}\r\n" for r in rows)).encode("utf-8")


def run_import(board: Path, cfg: AppConfig, data: bytes, **kwargs: Any) -> dict[str, Any]:
    return td.import_sheet(cfg, board, data, source="team-dates.csv", **kwargs)


def effective(board: Path) -> dict[int, tuple[str | None, str | None]]:
    with db.session(board) as conn:
        return {i["work_item_id"]: (i["target_date"], i["target_date_field"]) for i in db.list_work_items(conn, MON)}


# =========================================================================== download


def test_download_lists_the_latest_items_with_the_date_in_effect(board: Path) -> None:
    with db.session(board) as conn:
        rows = td.export_rows(conn, MON)
    text = td.render_export_csv(rows)
    assert text.startswith("﻿" + HEADER)
    table = list(csv.reader(io.StringIO(text.lstrip("﻿"))))
    assert table[1:] == [  # by assignee, unassigned last; #9 is no longer active
        ["1", "'" + FORMULA, "Task", "Active", "Alex Alpha", ""],  # never run as a formula
        ["2", "Refund API", "Task", "Active", "Alex Alpha", "2026-12-18"],
        ["3", "Test plan", "Task", "Active", "Blair Bravo", ""],
        ["4", "Spike", "Task", "Active", "Unassigned", ""],
    ]
    assert [r["target_date_source"] for r in rows] == [None, "ado", None, None]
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

    by_file = td.read_sheet(sheet("1,,,,,03/04/2026", "2,,,,,12/18/2026"), default_order="DMY")
    assert [r.target_date for r in by_file.rows] == ["2026-03-04", "2026-12-18"]
    assert (by_file.date_order, by_file.date_order_reason) == ("MDY", "detected from row 3")
    by_config = td.read_sheet(sheet("1,,,,,03/04/2026"), default_order="DMY")
    assert by_config.rows[0].target_date == "2026-04-03"
    assert by_config.date_order_reason.startswith("from lead.date_order")
    assert td.read_sheet(sheet("1,,,,,03/04/2026"), default_order="MDY").rows[0].target_date == "2026-03-04"
    with pytest.raises(td.SheetError) as mixed:
        td.read_sheet(sheet("1,,,,,18/12/2026", "2,,,,,12/18/2026"), default_order="DMY")
    assert "mixes day-first and month-first" in mixed.value.problems[0]


def test_files_in_other_shapes_excel_produces(board: Path) -> None:
    semicolons = "ID;Title;Target date\r\n1;Caf\xe9;18/12/2026\r\n".encode("cp1252")  # European Excel, not UTF-8
    assert [(r.work_item_id, r.target_date) for r in td.read_sheet(semicolons, default_order="DMY").rows] == [
        (1, "2026-12-18")]
    unicode_text = "Target date\tID\r\n2026-12-18\t#2\r\n".encode("utf-16")  # Excel "Unicode Text"
    assert [(r.work_item_id, r.target_date) for r in td.read_sheet(unicode_text, default_order="DMY").rows] == [
        (2, "2026-12-18")]
    padded = b"\r\n,,\r\n" + sheet("1.0,,,,,2026-12-18", ",,,,,", "'3,,,,,")  # blank rows, header further down
    assert [(r.line, r.work_item_id, r.target_date) for r in td.read_sheet(padded, default_order="DMY").rows] == [
        (4, 1, "2026-12-18"), (6, 3, None)]


@pytest.mark.parametrize(("data", "fragment"), [
    (b"", "The file is empty."),
    (b"PK\x03\x04rest-of-a-zip", "Excel workbook (.xlsx)"),
    (b"Work,Due\r\n1,2026-12-18\r\n", "'ID' column and a 'Target date' column"),
])
def test_unusable_files_are_explained(data: bytes, fragment: str) -> None:
    with pytest.raises(td.SheetError) as err:
        td.read_sheet(data, default_order="DMY")
    assert fragment in err.value.message


def test_every_bad_row_is_listed(board: Path) -> None:
    with pytest.raises(td.SheetError) as err:
        td.read_sheet(sheet("abc,,,,,2026-12-18", "1,,,,,soon", "2,,,,,31/02/2026", "3,,,,,1999-01-01",
                            "4,,,,,2026-12-18", "4,,,,,2026-12-19", "4,,,,,2026-12-18"), default_order="DMY")
    assert err.value.message == "Nothing was saved: fix these rows and upload the file again."
    assert err.value.problems == [
        "Row 2: 'abc' is not a work item ID.",
        "Row 3 (#1): 'soon' is not a date (use YYYY-MM-DD, for example 2026-12-18).",
        "Row 4 (#2): '31/02/2026' is not a real date.",
        "Row 7: #4 is also on row 6 with a different date.",
        "Row 5 (#3): '1999-01-01' is outside 2000–2099.",
    ]


# =========================================================================== import


def test_import_sets_changes_and_clears_sheet_dates(board: Path, cfg: AppConfig) -> None:
    first = run_import(board, cfg, sheet("1,,,,,2026-12-09", "2,,,,,2026-12-18", "3,,,,,2026-12-21", "4,,,,,",
                                         "9,,,,,2026-12-31", "77,,,,,2026-12-31"))
    assert first["set"] == [{"id": 1, "target_date": "2026-12-09"}, {"id": 3, "target_date": "2026-12-21"},
                            {"id": 9, "target_date": "2026-12-31"}]  # #2 equals ADO's date: nothing to store
    assert (first["unchanged"], first["unknown_ids"], first["sheet_dates_total"]) == (2, [77], 3)
    assert effective(board) == {1: ("2026-12-09", "Manual"), 2: ("2026-12-18", "Microsoft.VSTS.Scheduling.TargetDate"),
                                3: ("2026-12-21", "Manual"), 4: (None, None)}

    second = run_import(board, cfg, sheet("1,,,,,", "2,,,,,2026-12-24", "3,,,,,2026-12-22"))
    assert second["cleared"] == [{"id": 1, "from": "2026-12-09"}]
    assert second["set"] == [{"id": 2, "target_date": "2026-12-24"}]  # the sheet now overrides ADO's date
    assert second["changed"] == [{"id": 3, "from": "2026-12-21", "to": "2026-12-22"}]
    assert effective(board)[1] == (None, None) and effective(board)[2] == ("2026-12-24", "Manual")

    third = run_import(board, cfg, sheet("2,,,,,"))  # empty cell: back to ADO's own date
    assert third["cleared"] == [{"id": 2, "from": "2026-12-24"}]
    assert effective(board)[2] == ("2026-12-18", "Microsoft.VSTS.Scheduling.TargetDate")
    kept = run_import(board, cfg, sheet("2,,,,,"))
    assert kept["ado_kept"] == [{"id": 2, "target_date": "2026-12-18"}] and "keep ADO's own date" in td.describe(kept)
    with db.session(board) as conn:
        runs = db.recent_runs(conn, run_type=td.RUN_TYPE)
        snapshot_rows = {r["work_item_id"]: r["target_date"] for r in conn.execute(
            "SELECT work_item_id, target_date FROM work_item_snapshots WHERE snapshot_date = ?", (MON,))}
    assert len(runs) == 3 and runs[0]["summary"] == {"source": "team-dates.csv", "set": 0, "changed": 0,
                                                    "cleared": 1, "unknown": 0}
    assert snapshot_rows == {1: None, 2: "2026-12-18", 3: None, 4: None}  # the ADO snapshot is never edited


def test_a_dry_run_or_a_bad_row_saves_nothing(board: Path, cfg: AppConfig) -> None:
    preview = run_import(board, cfg, sheet("1,,,,,2026-12-09"), dry_run=True)
    assert preview["set"] == [{"id": 1, "target_date": "2026-12-09"}] and td.describe(preview).startswith("Would save")
    with pytest.raises(td.SheetError):
        run_import(board, cfg, sheet("1,,,,,2026-12-09", "3,,,,,someday"))
    assert effective(board)[1] == (None, None)
    with db.session(board) as conn:
        assert db.manual_target_dates(conn) == {} and db.recent_runs(conn, run_type=td.RUN_TYPE) == []


def test_an_unedited_round_trip_through_excel_changes_nothing(board: Path, cfg: AppConfig) -> None:
    run_import(board, cfg, sheet("1,,,,,2026-12-09"))
    with db.session(board) as conn:
        exported = td.render_export_csv(td.export_rows(conn, MON))
    # Excel (en-IN) re-saves the dates day-first: 2026-12-09 → 09-12-2026, 2026-12-18 → 18-12-2026.
    resaved = exported.replace("2026-12-09", "09-12-2026").replace("2026-12-18", "18-12-2026").encode("utf-8-sig")
    result = run_import(board, cfg, resaved)
    assert (result["set"], result["changed"], result["cleared"], result["unchanged"]) == ([], [], [], 4)
    assert result["date_order"] == "DMY"
    assert td.describe(result).endswith("dates read as day-first (detected from row 3).")


def test_sheet_dates_drive_deadline_alerts(board: Path, cfg: AppConfig) -> None:
    run_import(board, cfg, sheet("1,,,,,2026-12-09"))  # two working days after Monday's snapshot
    evaluate_drift(cfg, board)
    with db.session(board) as conn:
        risks = [a for a in db.list_drift_alerts(conn, MON) if a["alert_type"] == "deadline_risk"]
    assert [(a["work_item_id"], a["severity"]) for a in risks] == [(1, "medium")]
    assert risks[0]["details"]["target_date_field"] == "Manual"


# =========================================================================== HTTP and dashboard


def test_download_and_upload_routes(board: Path, cfg: AppConfig) -> None:
    with _app(cfg, board) as client:
        download = client.get("/api/work-items/target-dates")
        listing = client.get("/api/work-items/target-dates", params={"format": "json"}).json()
        upload = client.post("/api/work-items/target-dates", content=sheet("1,,,,,2026-12-09", "77,,,,,2026-12-31"),
                             headers={"Content-Type": "text/csv", "X-File-Name": "dates%20(1).csv"})
        bad = client.post("/api/work-items/target-dates", content=sheet("2,,,,,next week"))
        big = client.post("/api/work-items/target-dates", content=b"x" * (td.MAX_UPLOAD_BYTES + 1))
        preview = client.post("/api/work-items/target-dates", params={"dry_run": "true"},
                              content=sheet("3,,,,,2026-12-21"))
        cross_site = client.post("/api/work-items/target-dates", content=sheet("3,,,,,2026-12-21"),
                                 headers={"Origin": "https://evil.example"})
    assert download.status_code == 200
    assert download.headers["content-disposition"] == 'attachment; filename="target-dates-2026-12-07.csv"'
    assert download.headers["content-type"].startswith("text/csv") and download.text.startswith("﻿ID,Title")
    assert listing["columns"] == list(td.EXPORT_COLUMNS) and len(listing["items"]) == 4
    body = upload.json()
    assert upload.status_code == 200 and body["set"] == [{"id": 1, "target_date": "2026-12-09"}]
    assert body["summary"].startswith("Saved: 1 new, 0 changed, 0 removed") and "#77" in body["summary"]
    assert body["drift"] == {"snapshot_date": MON, "alerts": 1}  # alerts were refreshed with the new date
    assert bad.status_code == 400 and bad.json()["detail"]["problems"] == [
        "Row 2 (#2): 'next week' is not a date (use YYYY-MM-DD, for example 2026-12-18)."]
    assert big.status_code == 413
    assert preview.json()["dry_run"] is True and "drift" not in preview.json()
    assert cross_site.status_code == 403
    with db.session(board) as conn:
        assert {wid: m["source"] for wid, m in db.manual_target_dates(conn).items()} == {1: "dates (1).csv"}


def test_download_needs_a_snapshot(db_path: Path, cfg: AppConfig) -> None:
    with _app(cfg, db_path) as client:
        assert client.get("/api/work-items/target-dates").status_code == 409


def test_dashboard_offers_the_sheet_and_labels_sheet_dates(board: Path, cfg: AppConfig) -> None:
    run_import(board, cfg, sheet("1,,,,,2026-12-09"))
    with _app(cfg, board) as client:
        html = client.get("/").text
    flat = " ".join(html.split())
    assert "Target dates sheet" in html and 'href="/api/work-items/target-dates" download' in html
    assert 'id="sheet-upload"' in html and 'id="sheet-file"' in html
    assert "1 item dated from the sheet · 2 still without a target date · last upload" in flat
    assert "(team-dates.csv: 1 new, 0 changed, 0 removed)" in flat
    assert '2026-12-09 <span class="field" title="Set in the target dates sheet">from sheet</span>' in html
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
    assert capsys.readouterr().out.startswith("ID,Title,Type")  # no BOM on a terminal

    out.write_text(out.read_text(encoding="utf-8-sig").replace("Blair Bravo,", "Blair Bravo,2026-12-21"),
                   encoding="utf-8")
    assert cli.main([*base, "import-target-dates", str(out), "--dry-run"]) == 0
    assert capsys.readouterr().out.startswith("Would save: 1 new")
    assert cli.main([*base, "import-target-dates", str(out)]) == 0
    printed = capsys.readouterr().out
    assert printed.startswith("Saved: 1 new, 0 changed, 0 removed") and "Drift re-evaluated for 2026-12-07" in printed

    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(sheet("3,,,,,tomorrow"))))
    assert cli.main([*base, "import-target-dates", "-"]) == 2
    err = capsys.readouterr().err
    assert "IMPORT FAILED: Nothing was saved" in err and "Row 2 (#3): 'tomorrow' is not a date" in err
    assert cli.main([*base, "import-target-dates", str(tmp_path / "missing.csv")]) == 2
    assert effective(board)[3] == ("2026-12-21", "Manual")
