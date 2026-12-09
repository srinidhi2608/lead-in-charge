"""Weekly member summaries: what a member reported in standups, with each mentioned item's ADO state.

The board covers one week (Monday 2026-12-07 to Wednesday) plus the Friday before as the baseline. Alex talks
about five items: one resolved, one that left the board, one still open, one handed to Blair and one id that is
not on the board. Three more items are assigned to Alex and change on the board (104 handed over to Alex, 106
idle, 107 new), but Alex never mentions them, so no report may show them.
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
from app.services import mentions
from app.services import reconciler as rc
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
                action_items: list[dict[str, Any]] | None = None, notes: str | None = None) -> None:
    """Store a meeting and its per-member extractions exactly as the reconciler would.

    By default the notes name every matched item by id, so the mention check keeps them all.
    """
    if notes is None:
        notes = "\n".join(f"- #{wid}: {text}" for rec in members.values() for wid, text in rec.get("items", {}).items())
    meeting = {
        "meeting_id": mid, "name": "Daily Standup", "started_at": f"{day}T04:00:00+00:00", "meeting_date": day,
        "source": "file", "url": None, "remote_updated_at": None, "attendees": [], "notes": notes,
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
    """Mentioned: 101 resolved · 102 off the board · 103 open · 105 handed to Blair · 999 unknown.
    Not mentioned: 104 handed to Alex · 106 idle · 107 new."""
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
        ALEX: {"items": {101: "Wrote the retry tests", 102: "Finished the refund API",
                         103: "Reviewed\tthe design\nwith QA"},
               "unplanned": ["Helped support with a production incident"]},
        BLAIR: {"items": {201: "Blair's private update"}, "blockers": ["Blair's blocker"]},
    }, action_items=[{"title": "Share the rollout plan", "assignee_name": "Alex Alpha", "assignee_email": None},
                     {"title": "Book the demo", "assignee_name": "Blair Bravo", "assignee_email": None}])
    put_standup(db_path, "m-tue", TUE, {
        ALEX: {"items": {101: "Fixed the flaky retry test", 105: "Handing the fraud rule to Blair", 999: ""},
               "unplanned": ["helped support with a  production incident"],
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


def test_report_lists_only_the_items_the_member_talked_about(week_board: Path, cfg: AppConfig) -> None:
    report = report_for(week_board, cfg)
    items = items_by_id(report)
    assert {wid: i["status"] for wid, i in items.items()} == {
        101: wr.RESOLVED, 102: wr.CLOSED, 103: wr.OPEN, 105: wr.REASSIGNED, 999: wr.NOT_ON_BOARD}
    assert [i["work_item_id"] for i in report["items"]] == [101, 102, 103, 105, 999]  # completed first
    for not_mentioned in ("Payment webhook", "Old spike", "Hotfix login", "#104", "#106", "#107"):
        assert not_mentioned not in json.dumps(report)

    resolved = items[101]
    assert (resolved["state_start"], resolved["state_end"], resolved["hours_logged"]) == ("Active", "Resolved", 6.0)
    assert resolved["completed"] and resolved["end_label"] == "Resolved"
    assert resolved["updates"] == [
        {"date": MON, "summary": "Wrote the retry tests", "meeting": "Daily Standup"},
        {"date": TUE, "summary": "Fixed the flaky retry test", "meeting": "Daily Standup"},
    ]
    assert items[102]["completed"] and items[102]["end_label"] == "Closed or moved off the board"
    assert (items[103]["completed"], items[103]["end_label"], items[103]["hours_logged"]) == (False, "Active", None)
    assert items[105]["reassigned_to"] == "Blair Bravo" and items[105]["end_label"] == "Reassigned to Blair Bravo"
    assert (items[999]["title"], items[999]["end_label"]) == ("Work item 999", "Not in the ADO snapshots")

    assert report["totals"] == {"items_mentioned": 5, "completed": 2, "standups": 2, "hours_logged": 6.0,
                                "unplanned": 1, "blockers": 1, "follow_ups": 1}
    assert report["unplanned"] == [{"text": "Helped support with a production incident", "dates": [MON, TUE]}]
    assert report["blockers"] == [{"text": "Waiting for vendor API keys", "dates": [TUE]}]
    assert report["follow_ups"] == [{"text": "Share the rollout plan", "dates": [MON]}]
    assert report["sources"] == {
        "standups": 3, "standups_failed": 1, "standup_dates": [MON, TUE], "circleback_enabled": True,
        "week_in_progress": False, "baseline_snapshot": FRI, "snapshots": [MON, TUE, WED],
    }
    notes = " ".join(report["notes"])
    assert "1 standup(s) could not be read" in notes and "in progress" not in notes
    assert "other work assigned to them in Azure DevOps is left out" in notes


def test_activity_rows_are_the_standup_lines(week_board: Path, cfg: AppConfig) -> None:
    rows = report_for(week_board, cfg)["rows"]
    assert [(r["date"], r["category"], r["work_item_id"]) for r in rows] == [
        (MON, wr.CAT_UPDATE, 101), (MON, wr.CAT_UPDATE, 102), (MON, wr.CAT_UPDATE, 103),
        (MON, wr.CAT_UNPLANNED, None), (MON, wr.CAT_FOLLOW_UP, None),
        (TUE, wr.CAT_UPDATE, 101), (TUE, wr.CAT_UPDATE, 105), (TUE, wr.CAT_UPDATE, 999),
        (TUE, wr.CAT_UNPLANNED, None), (TUE, wr.CAT_BLOCKER, None),
    ]  # nothing from WED: that standup failed, and board changes are never rows
    first = rows[0]
    assert (first["day"], first["member"], first["activity"], first["status"]) == (
        "Mon", "Alex Alpha", "Wrote the retry tests", "Resolved")
    assert rows[7]["activity"] == wr.MENTIONED and rows[6]["status"] == "Reassigned to Blair Bravo"


def test_a_report_only_holds_that_members_data(week_board: Path, cfg: AppConfig) -> None:
    alex = json.dumps(report_for(week_board, cfg))
    assert "Blair's private update" not in alex and "Blair's blocker" not in alex and "Book the demo" not in alex
    blair = report_for(week_board, cfg, BLAIR)
    assert {wid: i["status"] for wid, i in items_by_id(blair).items()} == {201: wr.OPEN}  # not 104 or 105
    assert blair["blockers"] == [{"text": "Blair's blocker", "dates": [MON]}]
    assert blair["follow_ups"] == [{"text": "Book the demo", "dates": [MON]}]
    assert "Wrote the retry tests" not in json.dumps(blair)


def test_the_same_line_twice_in_a_day_is_kept_once(week_board: Path, cfg: AppConfig) -> None:
    put_standup(week_board, "m-mon-2", MON, {ALEX: {"items": {101: "wrote the  retry tests"}}})
    updates = items_by_id(report_for(week_board, cfg))[101]["updates"]
    assert [(u["date"], u["summary"]) for u in updates] == [
        (MON, "Wrote the retry tests"), (TUE, "Fixed the flaky retry test")]


def test_reports_are_rebuilt_identically_from_stored_data(week_board: Path, cfg: AppConfig) -> None:
    assert report_for(week_board, cfg) == report_for(week_board, cfg)


def test_assigned_work_alone_gives_an_empty_summary(db_path: Path, config_dict: dict) -> None:
    cfg = parse_config(config_dict)  # Circleback off
    put_snapshot(db_path, MON, [row(101)])
    put_snapshot(db_path, TUE, [row(101, state="Resolved", cw=4.0)])
    report = report_for(db_path, cfg, today=date(2026, 12, 9))
    assert report["items"] == [] and report["rows"] == []
    assert report["totals"] == {"items_mentioned": 0, "completed": 0, "standups": 0, "hours_logged": 0,
                                "unplanned": 0, "blockers": 0, "follow_ups": 0}
    notes = " ".join(report["notes"])
    assert "Circleback is off" in notes and "This week is still in progress." in notes
    assert "No standup updates were recorded for this week." in wr.render_text(report)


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
    assert [(c["items_mentioned"], c["completed"], c["standups"], c["empty"]) for c in alex["cells"]] == [
        (0, 0, 0, True), (5, 2, 2, False), (0, 0, 0, True)]


# =========================================================================== output formats


def test_csv_and_tsv_are_safe_to_open_in_excel(week_board: Path, cfg: AppConfig) -> None:
    report = report_for(week_board, cfg)
    text = wr.render_csv(report)
    assert text.startswith("﻿")
    rows = list(csv.reader(io.StringIO(text.lstrip("﻿"))))
    # One row per item for the week, then the blocker, the unplanned job and the follow-up.
    assert rows[0] == list(wr.WEEK_COLUMNS) and len(rows) == 1 + 5 + 3 == len(report["week_rows"]) + 1
    design = next(r for r in rows if r[2] == "#103")
    assert design[3] == "'" + FORMULA_TITLE  # never evaluated as a formula
    assert design[4] == "Reviewed the design with QA"  # tabs and newlines flattened
    retry = next(r for r in rows if r[2] == "#101")
    assert retry == [MON, "Alex Alpha", "#101", "Checkout <b>retry</b> flow", "Fixed the flaky retry test",
                     wr.CAT_UPDATE, "Resolved", "Mon, Tue"]
    assert next(r for r in rows if r[2] == "#999")[4] == wr.MENTIONED
    assert [r[5] for r in rows[6:]] == [wr.CAT_BLOCKER, wr.CAT_UNPLANNED, wr.CAT_FOLLOW_UP]
    assert rows[7][4:] == ["Helped support with a production incident", wr.CAT_UNPLANNED, "", "Mon, Tue"]
    tsv = wr.render_tsv(report).splitlines()
    assert len(tsv) == len(rows) and all(line.count("\t") == len(wr.WEEK_COLUMNS) - 1 for line in tsv)
    daily = list(csv.reader(io.StringIO(wr.render_csv(report, wr.LAYOUT_DAILY).lstrip("﻿"))))
    assert daily[0] == list(wr.DAILY_COLUMNS) and len(daily) == len(report["rows"]) + 1
    assert [r[5] for r in daily if r[3] == "#101"] == ["Wrote the retry tests", "Fixed the flaky retry test"]
    assert wr.excel_safe("+1 555") == "'+1 555" and wr.excel_safe("@user") == "'@user" and wr.excel_safe(3.0) == "3"
    assert wr.filename(report, "csv") == "weekly-summary-dev.alpha-2026-12-07.csv"


def test_text_summary_is_short_one_line_per_item(week_board: Path, cfg: AppConfig) -> None:
    text = wr.render_text(report_for(week_board, cfg))
    assert text == (
        "Weekly summary: Alex Alpha, week of 7 Dec – 11 Dec 2026\n"
        f"{wr.DISCLAIMER}\n"
        "\n"
        "5 items discussed in 2 standups · 2 completed · 6h logged in ADO · 1 blocker\n"
        "1 standup could not be read and is missing.\n"
        "The gist is not written yet: each item shows its latest standup update.\n"
        "\n"
        "Completed\n"
        "- #101 Checkout <b>retry</b> flow (Active → Resolved, 6h): Fixed the flaky retry test\n"
        "- #102 Refund API (closed or off the board): Finished the refund API\n"
        "\n"
        "In progress\n"
        f"- #103 {FORMULA_TITLE} (Active): Reviewed the design with QA\n"
        "- #105 Fraud rule (reassigned to Blair Bravo): Handing the fraud rule to Blair\n"
        "- #999 Work item 999 (not in ADO)\n"
        "\n"
        "Blockers: Waiting for vendor API keys\n"
        "Unplanned: Helped support with a production incident\n"
        "Follow-ups: Share the rollout plan\n"
    )
    # Only the latest update of each item; the day-by-day lines stay in the tracker rows.
    assert "Wrote the retry tests" not in text
    assert "Wrote the retry tests" in [r["activity"] for r in report_for(week_board, cfg)["rows"]]


def test_long_updates_are_cut_to_whole_sentences() -> None:
    two = "Wrote the retry tests. Then paired with QA on the flaky one."
    assert wr.brief(two) == two  # both fit
    first = "Wrote the retry tests for the checkout flow and the refund flow, with the edge cases QA listed."
    assert wr.brief(f"{first} Then paired with QA on the flaky one, which took most of the afternoon.") == first
    one = "Fixed the bug in v1.2 of the retry, e.g. the timeout"
    assert wr.brief(one) == one  # no sentence break inside a version number or "e.g."
    long = "Reworked " + "the retry policy and " * 10 + "the timeouts"
    assert len(wr.brief(long)) <= wr.BRIEF_CHARS and wr.brief(long).endswith("…")


def test_updates_are_the_standup_words_not_the_title(db_path: Path, cfg: AppConfig, frozen_today: None) -> None:
    """The model's summaries only repeat the titles: the summary shows what the notes say about each item."""
    put_snapshot(db_path, MON, [row(301, title="Payment retry for declined cards"), row(302, title="Refund report"),
                                row(303, title="Login SSO")])
    notes = ("### Alex Alpha\n"
             "- Finished the payment retry logic; PR is in review.\n"
             "- Started the refund report. Blocked on test data from QA.\n"
             "- Login SSO\n"
             "### Blair Bravo\n"
             "- Tested the payment retry flow, found two bugs.")
    put_standup(db_path, "m-1", MON, {ALEX: {"items": {
        301: "Payment retry for declined cards", 302: "Working on the refund report", 303: "Login SSO"}}},
        notes=notes)
    with _app(cfg, db_path) as client:  # the app start adds what was said to the stored extraction
        html = client.get("/reports/weekly", params={"member": ALEX, "week": MON}).text
        text = client.get("/api/reports/weekly", params={"member": ALEX, "week": MON, "format": "text"}).text
        standups = client.get("/").text
    assert "- #301 Payment retry for declined cards (Active): Finished the payment retry logic; PR is in review.\n" \
        in text
    assert "- #302 Refund report (Active): Started the refund report. Blocked on test data from QA.\n" in text
    assert "- #303 Login SSO (Active)\n" in text  # only the title was said: a mention with no details
    assert "Tested the payment retry flow" not in text  # Blair's line is not Alex's update
    assert "Mentioned, no details" in html
    assert '<div class="field">Finished the payment retry logic; PR is in review.</div>' in standups


def test_items_the_meeting_never_refers_to_are_left_out(db_path: Path, cfg: AppConfig) -> None:
    """A model that hands back every listed item: only the ones the notes talk about reach the summary."""
    put_snapshot(db_path, MON, [row(301, title="Payment retry for declined cards"), row(302, title="Refund report"),
                                row(303, title="Login SSO"), row(304, title="Fraud rules engine")])
    put_standup(db_path, "m-all", MON, {ALEX: {"items": {
        301: "Finished the retry logic", 302: "Working on the refund report", 303: "No update provided",
        304: "Continuing work on fraud rules"}}},
        notes="Alex: retries are done; started the refund reports. Blair: SSO is blocked.")
    with db.session(db_path) as conn, db.transaction(conn):
        recheck = rc.recheck_mentions(conn, now=NOW.isoformat())
    assert (recheck.rows, recheck.rows_trimmed, recheck.items_left_out) == (1, 1, 2)
    report = report_for(db_path, cfg, today=date(2026, 12, 9))
    assert [i["work_item_id"] for i in report["items"]] == [301, 302]
    assert "Fraud" not in wr.render_text(report) and "SSO" not in wr.render_text(report)
    with db.session(db_path) as conn:
        (rec,) = db.list_reconciliations(conn)
        assert (rec["unmentioned_item_ids"], rec["mention_check"]) == ([303, 304], mentions.MENTION_CHECK_VERSION)
        again = rc.recheck_mentions(conn, now=NOW.isoformat())
    assert again.rows == 0  # already checked: not read again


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
    assert "Old spike" not in html and "Payment webhook" not in html  # assigned, never mentioned


def test_report_page_is_concise(week_board: Path, cfg: AppConfig, frozen_today: None) -> None:
    with _app(cfg, week_board) as client:
        html = client.get("/reports/weekly", params={"member": ALEX, "week": MON}).text
    flat = " ".join(html.split())
    assert 'class="kpi' not in html  # one line instead of six tiles
    assert "<span>5 items discussed in 2 standups</span>" in flat
    good = '<svg class="ic" aria-hidden="true"><use href="#i-good"/></svg>'
    assert f'<span class="sev st-good">{good}2 completed</span>' in flat
    assert '<use href="#i-warning"/></svg>1 blocker</span>' in flat and "6h logged in ADO" in flat
    assert '<p class="caveat">1 standup could not be read and is missing.</p>' in html
    items = html[html.index('<table class="items">'):]
    items = items[: items.index("</table>")]
    assert items.count("<tr>") == 1 + 5  # header + one row per item
    assert "<th>Latest standup update</th>" in items  # no gist written yet
    assert "Fixed the flaky retry test" in items and "Wrote the retry tests" not in items  # latest update only
    assert "Active → Resolved, 6h" in items and "Reassigned to Blair Bravo" in items and "Left the board" in items
    assert "<h2>Also from the standups</h2>" in html and "Waiting for vendor API keys" in html
    # The day-by-day lines and the notes are there, folded away.
    lines = len(report_for(week_board, cfg)["rows"])
    assert f"<details class=\"card\">\n    <summary>Day by day: {lines} standup lines" in html and lines == 10
    assert "/api/reports/weekly?member=dev.alpha@example.com&amp;week=2026-12-07&amp;format=csv&amp;rows=daily" in html
    assert "<details class=\"card\" open" not in html and "<summary>How this was built</summary>" in html


def test_a_quiet_week_shows_no_empty_sections(db_path: Path, cfg: AppConfig, frozen_today: None) -> None:
    put_snapshot(db_path, MON, [row(101, title="Checkout retry flow")])
    put_standup(db_path, "m-1", MON, {ALEX: {"items": {101: "Wrote the retry tests"}}})
    with _app(cfg, db_path) as client:
        html = client.get("/reports/weekly", params={"member": ALEX, "week": MON}).text
    assert "Also from the standups" not in html and "blocker" not in html
    assert "<span>0 completed</span>" in " ".join(html.split())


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
    assert "5 items discussed · 2 done" in html and "1 blocker" in html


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
    assert out_file.read_text(encoding="utf-8-sig").startswith("Week of,Member,Work item,Title,Update")
    assert cli.main([*base, "weekly-report", "--member", ALEX, "--week", MON, "--format", "csv", "--daily",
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
