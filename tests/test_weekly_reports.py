"""Weekly member summaries: built only from stored ADO snapshots and standup extractions.

The board covers one week (Monday 2026-12-07 to Wednesday) plus the Friday before as the baseline. Every
status a work item can have this week appears once, so the expectations below pin the whole model.
"""

from __future__ import annotations

import csv
import io
import json
import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from app import cli, db
from app.config import AppConfig, parse_config
from app.services import weekly_report as wr

from .test_phase2_drift import ALEX, BLAIR, BOT, MON, put_snapshot, wi
from .test_phase3_circleback_llm import _app

FRI, TUE, WED = "2026-12-04", "2026-12-08", "2026-12-09"
NEXT_MON = date(2026, 12, 14)
NOW = datetime(2026, 12, 14, 6, 0, tzinfo=UTC)
FORMULA_TITLE = '=HYPERLINK("https://evil.example","click")'


# =========================================================================== helpers


def row(wid: int, *, cw: float | None = None, **kwargs: Any) -> dict[str, Any]:
    item = wi(wid, **kwargs)
    item["completed_work"] = cw
    return item


def put_standup(db_path: Path, mid: str, day: str, members: dict[str, dict[str, Any]], *,
                action_items: list[dict[str, Any]] | None = None) -> None:
    """Store a meeting and its per-member extractions exactly as the reconciler would."""
    meeting = {
        "meeting_id": mid, "name": "Daily Standup", "started_at": f"{day}T04:00:00+00:00", "meeting_date": day,
        "source": "file", "url": None, "remote_updated_at": None, "attendees": [], "notes": "notes",
        "action_items": action_items or [], "transcript": [], "content_sha256": f"sha-{mid}",
    }
    now = db.utc_now_iso()
    with db.session(db_path) as conn, db.transaction(conn):
        db.upsert_meeting(conn, meeting, now=now)
        for email, rec in members.items():
            db.save_reconciliation(conn, {
                "meeting_id": mid, "member_email": email, "meeting_date": day, "snapshot_date": day,
                "match_method": "email",
                "matched_items": [{"id": wid, "summary": text} for wid, text in rec.get("items", {}).items()],
                "unplanned_work": rec.get("unplanned", []), "blockers": rec.get("blockers", []),
                "off_board_ratio": 0.2, "dropped_item_ids": [], "llm_provider": "ollama", "llm_model": "test",
                "llm_mode": "local", "attempts": 1, "status": rec.get("status", "success"),
                "error": None if rec.get("status", "success") == "success" else "invalid JSON twice",
                "meeting_sha256": f"sha-{mid}",
            }, now=now)


@pytest.fixture
def week_board(db_path: Path) -> Path:
    """101 resolved · 102 closed · 103 standups only · 104 handed to Alex · 105 handed to Blair · 106 idle · 107 new."""
    put_snapshot(db_path, FRI, [
        row(101, rw=8.0, cw=0.0, title="Checkout <b>retry</b> flow"), row(102, title="Refund API"),
        row(103, rw=2.0, title=FORMULA_TITLE), row(104, email=BLAIR, title="Payment webhook"),
        row(105, title="Fraud rule"), row(106, state="New", target="2026-12-18", title="Old spike"),
        row(201, email=BLAIR),
    ])
    put_snapshot(db_path, MON, [
        row(101, rw=8.0, cw=0.0, title="Checkout <b>retry</b> flow"), row(102, title="Refund API"),
        row(103, rw=2.0, title=FORMULA_TITLE), row(104, email=BLAIR, title="Payment webhook"),
        row(105, title="Fraud rule"), row(106, state="New", target="2026-12-18", title="Old spike"),
        row(201, email=BLAIR),
    ])
    put_snapshot(db_path, TUE, [
        row(101, rw=4.0, cw=3.0, title="Checkout <b>retry</b> flow"),
        row(103, rw=2.0, title=FORMULA_TITLE), row(104, title="Payment webhook"),
        row(105, title="Fraud rule"), row(106, state="New", target="2026-12-18", title="Old spike"),
        row(107, title="Hotfix login"), row(201, email=BLAIR),
    ])
    put_snapshot(db_path, WED, [
        row(101, state="Resolved", rw=0.0, cw=6.0, title="Checkout <b>retry</b> flow"),
        row(103, rw=2.0, title=FORMULA_TITLE), row(104, rw=3.0, title="Payment webhook"),
        row(105, email=BLAIR, title="Fraud rule"), row(106, state="New", target="2026-12-18", title="Old spike"),
        row(107, title="Hotfix login"), row(201, email=BLAIR),
    ])
    put_standup(db_path, "m-mon", MON, {
        ALEX: {"items": {101: "Wrote the retry tests", 103: "Reviewed\tthe design\nwith QA"},
               "unplanned": ["Helped support with a production incident"]},
        BLAIR: {"items": {201: "Blair's private update"}, "blockers": ["Blair's blocker"]},
    }, action_items=[{"title": "Share the rollout plan", "assignee_name": "Alex Alpha", "assignee_email": None},
                     {"title": "Book the demo", "assignee_name": "Blair Bravo", "assignee_email": None}])
    put_standup(db_path, "m-tue", TUE, {
        ALEX: {"unplanned": ["helped support with a  production incident"],
               "blockers": ["Waiting for vendor API keys"]},
    })
    put_standup(db_path, "m-wed", WED, {ALEX: {"status": "failed"}})
    return db_path


def report_for(db_path: Path, cfg: AppConfig, member: str = ALEX, *, today: date = NEXT_MON,
               week: str = MON) -> dict[str, Any]:
    with db.session(db_path) as conn:
        return wr.build_weekly_report(conn, cfg, member, wr.Week.parse(week, today), today=today, now=NOW)


def items_by_id(report: dict[str, Any]) -> dict[int, dict[str, Any]]:
    return {i["work_item_id"]: i for i in report["items"]}


@pytest.fixture
def cfg(config_dict: dict[str, Any]) -> AppConfig:
    return parse_config({**config_dict, "circleback": {"enabled": True}})


# =========================================================================== weeks


def test_weeks_start_on_monday_and_future_weeks_are_refused() -> None:
    week = wr.Week.parse(WED, NEXT_MON)
    assert (week.iso, week.friday.isoformat(), week.end.isoformat()) == (MON, "2026-12-11", "2026-12-13")
    assert week.label == "7 Dec – 11 Dec 2026"
    assert wr.Week.parse(None, date(2026, 12, 9)).iso == MON
    with pytest.raises(wr.WeekError):
        wr.Week.parse("2026-12-21", NEXT_MON)
    with pytest.raises(wr.WeekError):
        wr.Week.parse("last week", NEXT_MON)


# =========================================================================== the report model


def test_report_combines_the_board_and_the_members_own_standups(week_board: Path, cfg: AppConfig) -> None:
    report = report_for(week_board, cfg)
    items = items_by_id(report)
    assert {wid: i["status"] for wid, i in items.items()} == {
        101: wr.RESOLVED, 102: wr.CLOSED, 103: wr.REPORTED, 104: wr.PROGRESSED, 105: wr.REASSIGNED,
        106: wr.IDLE, 107: wr.IDLE,
    }
    assert [i["work_item_id"] for i in report["items"]] == [102, 101, 104, 103, 105, 106, 107]  # completed first

    resolved = items[101]
    assert (resolved["state_start"], resolved["state_end"]) == ("Active", "Resolved")
    assert (resolved["remaining_start"], resolved["remaining_end"], resolved["hours_logged"]) == (8.0, 0.0, 6.0)
    assert [(e["date"], e["hours"]) for e in resolved["events"]] == [(TUE, 3.0), (WED, 3.0)]
    assert resolved["events"][1]["text"] == "State Active → Resolved; Remaining work 4h → 0h; Completed work 3h → 6h"
    assert resolved["updates"] == [{"date": MON, "summary": "Wrote the retry tests", "meeting": "Daily Standup"}]
    assert items[102]["events"] == [{"date": TUE, "text": wr.LEFT_BOARD, "hours": None}]
    assert items[104]["events"][0]["text"] == "Assigned from Blair Bravo"
    assert (items[104]["remaining_start"], items[104]["remaining_end"]) == (4.0, 3.0)
    assert items[105]["reassigned_to"] == "Blair Bravo" and items[105]["end_label"] == "Reassigned to Blair Bravo"
    assert items[107]["events"][0]["text"] == "New on the board: Active"
    assert items[106]["target_date"] == "2026-12-18"

    assert report["totals"] == {"items_worked": 4, "completed": 2, "standups": 2, "hours_logged": 6.0,
                                "unplanned": 1, "blockers": 1, "follow_ups": 1}
    assert report["unplanned"] == [{"text": "Helped support with a production incident", "dates": [MON, TUE]}]
    assert report["blockers"] == [{"text": "Waiting for vendor API keys", "dates": [TUE]}]
    assert report["follow_ups"] == [{"text": "Share the rollout plan", "dates": [MON]}]
    assert report["sources"] | {"snapshots": None} == {
        "baseline_snapshot": FRI, "snapshots": None, "standups": 3, "standups_failed": 1,
        "circleback_enabled": True, "week_in_progress": False, "data_until": WED,
    }
    assert any("1 standup(s) could not be read" in n for n in report["notes"])
    assert not any("in progress" in n for n in report["notes"])


def test_activity_rows_are_dated_and_ordered_for_the_tracker(week_board: Path, cfg: AppConfig) -> None:
    rows = report_for(week_board, cfg)["rows"]
    assert [(r["date"], r["category"], r["work_item_id"]) for r in rows] == [
        (MON, wr.CAT_STANDUP, 101), (MON, wr.CAT_STANDUP, 103), (MON, wr.CAT_UNPLANNED, None),
        (MON, wr.CAT_FOLLOW_UP, None),
        (TUE, wr.CAT_BOARD, 101), (TUE, wr.CAT_BOARD, 102), (TUE, wr.CAT_BOARD, 104), (TUE, wr.CAT_BOARD, 107),
        (TUE, wr.CAT_UNPLANNED, None), (TUE, wr.CAT_BLOCKER, None),
        (WED, wr.CAT_BOARD, 101), (WED, wr.CAT_BOARD, 104), (WED, wr.CAT_BOARD, 105),
    ]
    first = rows[0]
    assert (first["day"], first["member"], first["source"], first["status"]) == (
        "Mon", "Alex Alpha", wr.SOURCE_STANDUP, "Resolved")
    assert rows[4]["hours"] == 3.0 and rows[5]["status"] == "Closed or moved out"


def test_a_report_only_holds_that_members_data(week_board: Path, cfg: AppConfig) -> None:
    alex = json.dumps(report_for(week_board, cfg))
    assert "Blair's private update" not in alex and "Blair's blocker" not in alex and "Book the demo" not in alex
    blair = report_for(week_board, cfg, BLAIR)
    assert {wid: i["status"] for wid, i in items_by_id(blair).items()} == {
        104: wr.REASSIGNED, 105: wr.IDLE, 201: wr.REPORTED}
    assert items_by_id(blair)[105]["events"][0]["text"] == "Assigned from Alex Alpha"
    assert blair["blockers"] == [{"text": "Blair's blocker", "dates": [MON]}]
    assert "Wrote the retry tests" not in json.dumps(blair)


def test_reports_are_rebuilt_identically_from_stored_data(week_board: Path, cfg: AppConfig) -> None:
    assert report_for(week_board, cfg) == report_for(week_board, cfg)


def test_week_in_progress_without_a_baseline_and_without_standups(db_path: Path, config_dict: dict) -> None:
    cfg = parse_config(config_dict)  # Circleback off
    put_snapshot(db_path, MON, [row(101)])
    report = report_for(db_path, cfg, today=date(2026, 12, 9))
    notes = " ".join(report["notes"])
    assert "still in progress: board data up to 2026-12-07" in notes
    assert "no sync before this week" in notes and "Circleback is off" in notes
    assert report["totals"]["items_worked"] == 0 and items_by_id(report)[101]["status"] == wr.IDLE


def test_unknown_and_excluded_members_are_refused(week_board: Path, cfg: AppConfig) -> None:
    put_standup(week_board, "m-bot", MON, {BOT: {"items": {}}})
    with db.session(week_board) as conn:
        for who in ("nobody@example.com", BOT, ""):
            with pytest.raises(wr.UnknownMemberError):
                wr.build_weekly_report(conn, cfg, who, wr.Week.parse(MON, NEXT_MON), today=NEXT_MON)
        assert wr.resolve_member(conn, cfg, " Dev.Alpha@Example.com ") == ALEX
        assert [m["email"] for m in wr.list_members(conn, cfg)] == [ALEX, BLAIR]


def test_team_overview_and_week_picker(week_board: Path, cfg: AppConfig) -> None:
    with db.session(week_board) as conn:
        weeks = wr.available_weeks(conn, NEXT_MON)
        overview = wr.team_overview(conn, cfg, today=NEXT_MON)
    assert [w.iso for w in weeks] == ["2026-12-14", MON, "2026-11-30"]
    assert [w["start"] for w in overview["weeks"]] == ["2026-11-30", MON, "2026-12-14"]
    alex = next(m for m in overview["members"] if m["email"] == ALEX)
    assert [(c["items_worked"], c["completed"], c["standups"], c["empty"]) for c in alex["cells"]] == [
        (0, 0, 0, True), (4, 2, 2, False), (0, 0, 0, True)]


# =========================================================================== output formats


def test_csv_and_tsv_are_safe_to_open_in_excel(week_board: Path, cfg: AppConfig) -> None:
    report = report_for(week_board, cfg)
    text = wr.render_csv(report)
    assert text.startswith("﻿")
    rows = list(csv.reader(io.StringIO(text.lstrip("﻿"))))
    assert rows[0] == list(wr.ROW_COLUMNS) and len(rows) == len(report["rows"]) + 1
    design = next(r for r in rows if r[3] == "#103")
    assert design[4] == "'" + FORMULA_TITLE  # never evaluated as a formula
    assert design[5] == "Reviewed the design with QA"  # tabs and newlines flattened
    tsv = wr.render_tsv(report).splitlines()
    assert len(tsv) == len(rows) and all(line.count("\t") == len(wr.ROW_COLUMNS) - 1 for line in tsv)
    assert wr.excel_safe("+1 555") == "'+1 555" and wr.excel_safe("@user") == "'@user" and wr.excel_safe(3.0) == "3"
    assert wr.filename(report, "csv") == "weekly-summary-dev.alpha-2026-12-07.csv"


def test_text_summary_is_a_draft_for_the_member_to_check(week_board: Path, cfg: AppConfig) -> None:
    text = wr.render_text(report_for(week_board, cfg))
    assert text.startswith("Weekly summary: Alex Alpha (dev.alpha@example.com)\nWeek of 7 Dec – 11 Dec 2026\n")
    assert wr.DISCLAIMER in text
    for line in (
        "- #101 Checkout <b>retry</b> flow (Task): Active → Resolved, remaining 8h → 0h, 6h logged",
        "- #102 Refund API (Task): closed or moved out of the area",
        "    Mon 7 Dec: Wrote the retry tests",
        "- Mon 7 Dec, Tue 8 Dec: Helped support with a production incident",
        "- Tue 8 Dec: Waiting for vendor API keys",
        "- Mon 7 Dec: Share the rollout plan",
        "- #106 Old spike (Task): New, target 2026-12-18",
    ):
        assert line in text
    sections = ["Completed", "Worked on", "Reported in standups", "Handed over", "Unplanned work", "Blockers raised",
                "Follow-ups from standups", "Still open, no progress recorded this week", "Notes"]
    assert all(f"\n{s}" in text for s in sections)
    assert [text.index(f"\n{s}") for s in sections] == sorted(text.index(f"\n{s}") for s in sections)


# =========================================================================== HTTP, dashboard and CLI


@pytest.fixture
def frozen_today(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.cli
    import app.main

    monkeypatch.setattr(app.main, "_today", lambda cfg: NEXT_MON)
    monkeypatch.setattr(app.cli, "_today", lambda cfg: NEXT_MON)


def test_weekly_report_api_formats_and_errors(week_board: Path, cfg: AppConfig, frozen_today: None) -> None:
    with _app(cfg, week_board) as client:
        data = client.get("/api/reports/weekly", params={"member": ALEX, "week": WED}).json()
        csv_resp = client.get("/api/reports/weekly", params={"member": ALEX, "week": MON, "format": "csv"})
        text_resp = client.get("/api/reports/weekly", params={"member": ALEX, "week": MON, "format": "text"})
        overview = client.get("/api/reports/weekly/overview", params={"weeks": 2}).json()
        missing = client.get("/api/reports/weekly", params={"member": "nobody@example.com"})
        bad_week = client.get("/api/reports/weekly", params={"member": ALEX, "week": "soon"})
        future = client.get("/api/reports/weekly", params={"member": ALEX, "week": "2026-12-21"})
    assert data["week"]["start"] == MON and data["totals"]["completed"] == 2
    assert csv_resp.headers["content-type"].startswith("text/csv")
    assert csv_resp.headers["content-disposition"] == 'attachment; filename="weekly-summary-dev.alpha-2026-12-07.csv"'
    assert csv_resp.content.startswith("﻿".encode())
    assert text_resp.text.startswith("Weekly summary: Alex Alpha")
    assert [w["start"] for w in overview["weeks"]] == [MON, "2026-12-14"]
    assert (missing.status_code, bad_week.status_code, future.status_code) == (404, 400, 400)


def test_report_page_escapes_board_text_and_offers_copy_and_email(
    week_board: Path, cfg: AppConfig, frozen_today: None
) -> None:
    with _app(cfg, week_board) as client:
        page = client.get("/reports/weekly", params={"member": ALEX, "week": MON})
    assert page.status_code == 200
    html = page.text
    assert "Weekly summary · Alex Alpha" in html and "Week of 7 Dec – 11 Dec 2026" in html
    assert "Checkout &lt;b&gt;retry&lt;/b&gt; flow" in html and "<b>retry</b>" not in html
    assert 'data-copy="copy-tsv"' in html and 'id="copy-tsv"' in html and 'id="copy-text"' in html
    assert 'href="mailto:dev.alpha@example.com?subject=Weekly%20summary%20to%20check' in html
    assert "/api/reports/weekly?member=dev.alpha@example.com&amp;week=2026-12-07&amp;format=csv" in html
    assert "week=2026-11-30" in html and "week=2026-12-14" in html  # previous / next week links
    assert "innerHTML" not in html


def test_long_summaries_leave_a_placeholder_in_the_email_link() -> None:
    from app.main import MAILTO_LIMIT, weekly_mailto

    report = {"member": {"email": ALEX}, "week": {"label": "7 Dec – 11 Dec 2026"}}
    short, has_body = weekly_mailto(report, "Short summary")
    assert has_body and "Short%20summary" in short and "%0D%0A" in short
    long, has_body = weekly_mailto(report, "x" * 5000)
    assert not has_body and len(long) <= MAILTO_LIMIT and "Paste%20the%20summary%20here" in long


def test_dashboard_weekly_reports_tab(week_board: Path, cfg: AppConfig, frozen_today: None) -> None:
    with _app(cfg, week_board) as client:
        html = client.get("/").text
    assert 'id="tab-reports"' in html and 'id="panel-reports"' in html
    assert f'<option value="{ALEX}">Alex Alpha (Dev)</option>' in html
    assert '<option value="2026-12-07" selected>Week of 7 Dec – 11 Dec 2026</option>' in html  # Monday: last week
    assert "/reports/weekly?member=dev.alpha%40example.com&amp;week=2026-12-07" in html
    assert "4 worked on · 2 done" in html and "1 blocker" in html


def test_cli_weekly_report_and_backup(week_board: Path, config_dict: dict, tmp_path: Path, frozen_today: None,
                                      capsys: pytest.CaptureFixture) -> None:
    cfg_path = tmp_path / "lead-config.yaml"
    cfg_path.write_text(yaml.safe_dump({**config_dict, "circleback": {"enabled": True}}), encoding="utf-8")
    base = ["--config", str(cfg_path), "--db", str(week_board)]

    assert cli.main([*base, "weekly-report", "--member", ALEX, "--week", WED]) == 0
    assert capsys.readouterr().out.startswith("Weekly summary: Alex Alpha")
    out_file = tmp_path / "alex.csv"
    assert cli.main([*base, "weekly-report", "--member", ALEX, "--week", MON, "--format", "csv",
                     "--output", str(out_file)]) == 0
    assert out_file.read_text(encoding="utf-8-sig").startswith("Date,Day,Member,Work item")
    assert cli.main([*base, "weekly-report", "--member", "nobody@example.com"]) == 2
    assert "not a team member" in capsys.readouterr().err

    target = tmp_path / "backups" / "copy.db"
    assert cli.main(["--db", str(week_board), "backup-db", "--to", str(target)]) == 0
    with sqlite3.connect(target) as copy:
        assert copy.execute("SELECT COUNT(*) FROM standup_reconciliations").fetchone()[0] == 4
        assert copy.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
    assert (target.stat().st_mode & 0o777, target.parent.stat().st_mode & 0o777) == (0o600, 0o700)  # team data
    assert cli.main(["--db", str(week_board), "backup-db", "--to", str(target)]) == 2  # never overwrites
    assert cli.main(["--db", str(tmp_path / "missing.db"), "backup-db"]) == 2
    assert "already exists" in capsys.readouterr().err
