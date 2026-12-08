"""Phase 2: working-day calendar, snapshot deltas, deterministic drift alerts, digest and dashboard views."""

from __future__ import annotations

import json
import random
import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from app import cli, db
from app.config import AppConfig, parse_config
from app.main import create_app
from app.services import dashboard
from app.services.delta_engine import (
    ALERT_DEADLINE,
    ALERT_STALL,
    ALERT_WIP,
    HZ_DUE_SOON,
    HZ_LATER,
    HZ_MISSING,
    HZ_NEAR,
    HZ_OVERDUE,
    NoSnapshotError,
    WorkingCalendar,
    analyze_snapshot,
    classify_horizon,
    evaluate_drift,
    render_markdown,
)
from app.services.sync_service import run_ado_sync

from .conftest import FakeAdo

ALEX, BLAIR, BOT = "dev.alpha@example.com", "qa.bravo@example.com", "build.bot@example.com"
NAMES = {ALEX: "Alex Alpha", BLAIR: "Blair Bravo", BOT: "Build Bot"}
MON = "2026-12-07"  # a Monday; snapshot dates are lead-local (Asia/Kolkata in the fixtures)


def changed_on(day: str) -> str:
    """A UTC ChangedDate that falls on ``day`` in the lead's time zone (IST, UTC+5:30)."""
    return f"{day}T06:00:00+00:00"


def wi(wid: int, *, state: str = "Active", email: str | None = ALEX, rw: float | None = 4.0,
       changed: str | None = None, target: str | None = None, title: str | None = None,
       wit: str = "Task") -> dict[str, Any]:
    return {
        "work_item_id": wid, "title": title or f"Item {wid}", "work_item_type": wit, "state": state,
        "assigned_to_email": email, "assigned_to_name": NAMES.get(email) if email else None,
        "area_path": "Payments Platform\\Checkout", "iteration_path": None, "activity": None,
        "remaining_work": rw, "original_estimate": None, "completed_work": None, "story_points": None,
        "priority": None, "target_date": target,
        "target_date_field": "Microsoft.VSTS.Scheduling.TargetDate" if target else None,
        "changed_date": changed if changed is not None else changed_on(MON), "created_date": None,
    }


def put_snapshot(db_path: Path, day: str, items: list[dict[str, Any]]) -> None:
    """Store a successful ADO snapshot for ``day`` (roster = non-excluded assignees)."""
    emails = sorted({i["assigned_to_email"] for i in items if i["assigned_to_email"] and i["assigned_to_email"] != BOT})
    roster = [
        {"email": e, "display_name": NAMES[e], "role": "Dev", "source": "assignee", "teams": [],
         "active_item_count": sum(1 for i in items if i["assigned_to_email"] == e)}
        for e in emails
    ]
    with db.session(db_path) as conn, db.transaction(conn):
        run_id = db.start_run(conn, "ado_sync", day, db.utc_now_iso())
        db.replace_ado_snapshot(conn, day, teams=[], roster=roster, work_items=items, captured_at=db.utc_now_iso())
        db.finish_run(conn, run_id, status="success", finished_at=db.utc_now_iso())


def analyze(db_path: Path, cfg: AppConfig, day: str = MON):
    with db.session(db_path) as conn:
        return analyze_snapshot(conn, cfg, day)


def alerts_of(analysis, alert_type: str) -> dict[Any, Any]:
    return {(a.member_email, a.work_item_id): a for a in analysis.alerts if a.alert_type == alert_type}


@pytest.fixture
def cfg(config_dict: dict[str, Any]) -> AppConfig:
    return parse_config(config_dict)


def cfg_with(config_dict: dict[str, Any], **thresholds: Any) -> AppConfig:
    return parse_config({**config_dict, "thresholds": thresholds})


# =========================================================================== working-day calendar


def test_working_days_skip_weekends() -> None:
    cal = WorkingCalendar()
    fri, mon = date(2026, 12, 4), date(2026, 12, 7)
    assert cal.working_days_between(fri, mon) == 1  # (Fri, Mon] holds only Monday
    assert cal.working_days_between(mon, mon) == 0
    assert cal.working_days_between(mon, mon + timedelta(days=7)) == 5
    assert cal.working_days_between(date(2026, 12, 5), date(2026, 12, 6)) == 0  # Sat → Sun
    assert cal.working_days_between(mon, fri) == -1  # reversed range is negative
    assert cal.shift(mon, 1) == date(2026, 12, 8)
    assert cal.shift(fri, 1) == mon
    assert cal.shift(mon, -5) == date(2026, 11, 30)
    assert cal.shift(mon, 0) == mon


def test_working_days_exclude_holidays_once() -> None:
    tue, sat = date(2026, 12, 8), date(2026, 12, 12)
    cal = WorkingCalendar([tue, sat])  # a weekend holiday must not be subtracted twice
    mon = date(2026, 12, 7)
    assert cal.working_days_between(mon, date(2026, 12, 9)) == 1  # only Wednesday counts
    assert cal.working_days_between(mon, mon + timedelta(days=7)) == 4
    assert not cal.is_working_day(tue) and cal.is_working_day(date(2026, 12, 9))
    assert cal.shift(mon, 1) == date(2026, 12, 9)


def test_working_days_match_a_naive_day_by_day_count() -> None:
    rng = random.Random(42)
    holidays = {date(2026, 12, 25), date(2027, 1, 1), date(2026, 12, 26)}
    cal = WorkingCalendar(holidays)
    for _ in range(300):
        a = date(2026, 11, 1) + timedelta(days=rng.randint(0, 120))
        b = a + timedelta(days=rng.randint(0, 90))
        naive = sum(
            1 for n in range(1, (b - a).days + 1)
            if (d := a + timedelta(days=n)).weekday() < 5 and d not in holidays
        )
        assert cal.working_days_between(a, b) == naive, (a, b)


def test_horizon_buckets() -> None:
    cal, mon = WorkingCalendar(), date(2026, 12, 7)
    assert classify_horizon(None, mon, cal, 2) == (HZ_MISSING, None)
    assert classify_horizon(date(2026, 12, 3), mon, cal, 2) == (HZ_OVERDUE, -2)  # Thu → Mon: Fri, Mon
    assert classify_horizon(mon, mon, cal, 2) == (HZ_DUE_SOON, 0)
    assert classify_horizon(date(2026, 12, 9), mon, cal, 2) == (HZ_DUE_SOON, 2)
    assert classify_horizon(date(2026, 12, 10), mon, cal, 2) == (HZ_NEAR, 3)
    assert classify_horizon(date(2026, 12, 21), mon, cal, 2) == (HZ_NEAR, 10)
    assert classify_horizon(date(2026, 12, 22), mon, cal, 2) == (HZ_LATER, 11)


# =========================================================================== stall


@pytest.mark.parametrize(
    ("last_change", "idle", "expected"),
    [
        ("2026-12-03", 2, None),        # Thu → Mon: Fri, Mon (limit - 1)
        ("2026-12-02", 3, "medium"),    # Wed → Mon: Thu, Fri, Mon (exactly the limit)
        ("2026-11-27", 6, "high"),      # twice the limit
    ],
)
def test_stall_threshold_boundary(db_path: Path, cfg: AppConfig, last_change: str, idle: int,
                                  expected: str | None) -> None:
    put_snapshot(db_path, MON, [wi(1, changed=changed_on(last_change))])
    analysis = analyze(db_path, cfg)
    assert analysis.insights[1].idle_working_days == idle
    stall = alerts_of(analysis, ALERT_STALL).get((ALEX, 1))
    assert (stall.severity if stall else None) == expected
    if stall:
        assert stall.details["last_activity"] == last_change
        assert f"No ADO activity for {idle} working days" in stall.summary


def test_stall_only_for_committed_states_and_not_excluded(db_path: Path, cfg: AppConfig) -> None:
    old = changed_on("2026-11-16")
    put_snapshot(db_path, MON, [
        wi(1, state="New", changed=old),            # not started: not a stall
        wi(2, state="Resolved", changed=old),       # closing: not a stall
        wi(3, state="in progress", changed=old),    # committed state, matched case-insensitively
        wi(4, email=BOT, changed=old),               # excluded identity: never alerted
        wi(5, email=None, state="Committed", changed=old),  # unassigned committed work is still reported
    ])
    stalls = alerts_of(analyze(db_path, cfg), ALERT_STALL)
    assert set(stalls) == {(ALEX, 3), (None, 5)}


def test_holiday_does_not_count_as_idle(db_path: Path, config_dict: dict[str, Any]) -> None:
    put_snapshot(db_path, MON, [wi(1, changed=changed_on("2026-12-02"))])  # idle Thu, Fri, Mon
    cfg = cfg_with(config_dict, holidays=["2026-12-04"])
    analysis = analyze(db_path, cfg)
    assert analysis.insights[1].idle_working_days == 2
    assert not alerts_of(analysis, ALERT_STALL)


def test_day_one_baseline_uses_changed_date(db_path: Path, cfg: AppConfig) -> None:
    """With a single snapshot, long-dormant items are flagged immediately from System.ChangedDate."""
    put_snapshot(db_path, MON, [wi(1, changed="2026-10-01T09:00:00Z"), wi(2, changed=changed_on(MON))])
    analysis = analyze(db_path, cfg)
    assert analysis.previous_snapshot_date is None
    assert analysis.insights[1].activity_source == "changed_date"
    assert set(alerts_of(analysis, ALERT_STALL)) == {(ALEX, 1)}
    assert alerts_of(analysis, ALERT_STALL)[(ALEX, 1)].severity == "high"


def test_changed_date_is_converted_to_the_lead_time_zone(db_path: Path, cfg: AppConfig) -> None:
    # 2026-12-02T20:00Z is Thursday 01:30 in Asia/Kolkata, so only Fri and Mon are idle.
    put_snapshot(db_path, MON, [wi(1, changed="2026-12-02T20:00:00Z")])
    analysis = analyze(db_path, cfg)
    assert analysis.insights[1].last_activity == "2026-12-03"
    assert not alerts_of(analysis, ALERT_STALL)


def test_changed_date_beats_coarse_snapshot_diffs_across_sync_gaps(db_path: Path, cfg: AppConfig) -> None:
    """No sync ran Mon–Thu; the change happened Monday, so by Friday 4 working days are idle."""
    put_snapshot(db_path, "2026-11-27", [wi(1, rw=8.0, changed=changed_on("2026-11-20"))])
    put_snapshot(db_path, "2026-12-04", [wi(1, rw=6.0, changed=changed_on("2026-11-30"))])
    analysis = analyze(db_path, cfg, "2026-12-04")
    assert analysis.insights[1].last_activity == "2026-11-30"
    assert analysis.insights[1].idle_working_days == 4
    assert (ALEX, 1) in alerts_of(analysis, ALERT_STALL)


def test_snapshot_history_is_the_fallback_without_changed_date(db_path: Path, cfg: AppConfig) -> None:
    put_snapshot(db_path, "2026-11-30", [wi(1, changed=""), wi(2, changed="")])
    put_snapshot(db_path, "2026-12-04", [wi(1, changed=""), wi(2, changed="", state="Committed")])
    put_snapshot(db_path, MON, [wi(1, changed=""), wi(2, changed="", state="Committed")])
    analysis = analyze(db_path, cfg)
    one, two = analysis.insights[1], analysis.insights[2]
    assert (one.activity_source, one.last_activity, one.unchanged_snapshots) == ("first_seen", "2026-11-30", 3)
    assert (two.activity_source, two.last_activity, two.unchanged_snapshots) == ("snapshot_diff", "2026-12-04", 2)
    assert set(alerts_of(analysis, ALERT_STALL)) == {(ALEX, 1)}  # 5 idle days vs 1


# =========================================================================== WIP inflation


def wip_history(db_path: Path, *, existing_progress: bool, new_items: int = 2) -> None:
    base = [wi(1, changed=changed_on("2026-11-30")), wi(2, changed=changed_on("2026-11-30"))]
    put_snapshot(db_path, "2026-11-30", base)  # exactly 5 working days before Monday 12-07
    today = [wi(1, changed=changed_on("2026-11-30")),
             wi(2, rw=2.0 if existing_progress else 4.0,
                changed=changed_on(MON if existing_progress else "2026-11-30"))]
    if existing_progress:
        today[0] = wi(1, rw=1.0, changed=changed_on(MON))
    today += [wi(100 + n, changed=changed_on(MON)) for n in range(new_items)]
    put_snapshot(db_path, MON, today)


def test_wip_inflation_when_existing_work_is_stuck(db_path: Path, cfg: AppConfig) -> None:
    wip_history(db_path, existing_progress=False)
    analysis = analyze(db_path, cfg)
    assert analysis.wip_baseline_date == "2026-11-30"
    wip = alerts_of(analysis, ALERT_WIP)[(ALEX, None)]
    assert wip.severity == "medium"
    assert wip.details["growth"] == 2 and wip.details["new_item_ids"] == [100, 101]
    assert wip.details["zero_progress_item_ids"] == [1, 2]
    assert wip.details["stalled_item_ids"] == [1, 2]  # also 5 working days idle
    assert "grew from 2 to 4 (+2) since 2026-11-30" in wip.summary


def test_no_wip_inflation_when_existing_work_progresses(db_path: Path, cfg: AppConfig) -> None:
    wip_history(db_path, existing_progress=True)
    assert not alerts_of(analyze(db_path, cfg), ALERT_WIP)


def test_no_wip_inflation_below_threshold(db_path: Path, cfg: AppConfig) -> None:
    wip_history(db_path, existing_progress=False, new_items=1)
    assert not alerts_of(analyze(db_path, cfg), ALERT_WIP)


def test_wip_inflation_high_severity_and_baseline_selection(db_path: Path, config_dict: dict[str, Any]) -> None:
    wip_history(db_path, existing_progress=False, new_items=4)
    put_snapshot(db_path, "2026-11-27", [wi(1)])  # older than the lookback date: not chosen
    put_snapshot(db_path, "2026-12-02", [wi(1), wi(2)])  # newer than the lookback date: not chosen
    analysis = analyze(db_path, cfg_with(config_dict, max_new_unplanned_items=2))
    assert analysis.wip_baseline_date == "2026-11-30"
    assert analysis.previous_snapshot_date == "2026-12-02"
    assert alerts_of(analysis, ALERT_WIP)[(ALEX, None)].severity == "high"


def test_wip_baseline_falls_back_to_earliest_snapshot(db_path: Path, cfg: AppConfig) -> None:
    put_snapshot(db_path, "2026-12-04", [wi(1, changed=changed_on("2026-12-01"))])
    put_snapshot(db_path, MON, [wi(1, changed=changed_on("2026-12-01")), wi(2), wi(3)])
    analysis = analyze(db_path, cfg)
    assert analysis.wip_baseline_date == "2026-12-04"
    assert (ALEX, None) in alerts_of(analysis, ALERT_WIP)


# =========================================================================== deadline risk


def test_deadline_risk(db_path: Path, cfg: AppConfig) -> None:
    """Without sheet dates, ADO's target date is the QA sign-off date; the alert names the item's stage."""
    put_snapshot(db_path, MON, [
        wi(1, target="2026-12-03"),                     # overdue (Fri, Mon) → high
        wi(2, target="2026-12-09"),                     # 2 working days → medium
        wi(3, target=MON),                              # due today → medium
        wi(4, target="2026-12-10"),                     # 3 working days: outside the window
        wi(5, target="2026-12-03", state="Resolved"),   # dev complete, but QA has not signed off in time
        wi(6, target=None),                             # missing target date: reported elsewhere
        wi(7, target="2026-12-03", email=BOT),          # excluded identity
    ])
    risks = alerts_of(analyze(db_path, cfg), ALERT_DEADLINE)
    assert {k[1]: a.severity for k, a in risks.items()} == {1: "high", 2: "medium", 3: "medium", 5: "high"}
    assert risks[(ALEX, 1)].summary == ("Drifting in Dev: QA sign-off was due 2026-12-03, 2 working days ago; "
                                         "still Active")
    assert risks[(ALEX, 2)].summary == "At risk in Dev: QA sign-off is due 2026-12-09, in 2 working days; still Active"
    assert risks[(ALEX, 3)].summary == "At risk in Dev: QA sign-off is due today, 2026-12-07; still Active"
    assert risks[(ALEX, 5)].summary == ("Drifting in QA automation: QA sign-off was due 2026-12-03, 2 working days "
                                         "ago; still Resolved")
    details = risks[(ALEX, 1)].details
    assert details["overdue"] is True and details["stage"] == "dev" and details["milestone"] == "qa_signoff"
    assert details["target_date_field"] == "Microsoft.VSTS.Scheduling.TargetDate"


def test_deadline_window_spans_weekends(db_path: Path, cfg: AppConfig) -> None:
    put_snapshot(db_path, "2026-12-04", [wi(1, target="2026-12-08"), wi(2, target="2026-12-09")])  # from a Friday
    risks = alerts_of(analyze(db_path, cfg, "2026-12-04"), ALERT_DEADLINE)
    assert set(risks) == {(ALEX, 1)}  # Tue is 2 working days after Fri; Wed is 3


# =========================================================================== deltas


def test_deltas_between_consecutive_snapshots(db_path: Path, cfg: AppConfig) -> None:
    put_snapshot(db_path, "2026-12-04", [
        wi(1, rw=8.0), wi(2, state="New"), wi(3, email=BLAIR), wi(4), wi(5, email=BLAIR, rw=2.0),
    ])
    put_snapshot(db_path, MON, [
        wi(1, rw=5.0), wi(2, state="Active"), wi(3, email=ALEX), wi(5, email=BLAIR, rw=3.0), wi(6, email=BLAIR),
    ])
    analysis = analyze(db_path, cfg)
    d = analysis.delta
    assert d.previous_snapshot_date == "2026-12-04"
    assert [(t["id"], t["from_state"], t["to_state"]) for t in d.state_transitions] == [(2, "New", "Active")]
    assert [(r["id"], r["change"]) for r in d.remaining_work_changes] == [(1, -3.0), (5, 1.0)]
    assert [n["id"] for n in d.new_items] == [6]
    assert [r["id"] for r in d.removed_items] == [4]
    assert [(r["id"], r["from_email"], r["assignee_email"]) for r in d.reassignments] == [(3, BLAIR, ALEX)]
    members = {m.email: m for m in analysis.members}
    assert members[ALEX].newly_assigned == [3]
    assert members[ALEX].no_longer_assigned == [4]
    assert members[ALEX].remaining_burned == 3.0 and members[ALEX].state_changes == 1
    assert members[BLAIR].newly_assigned == [6] and members[BLAIR].no_longer_assigned == [3]
    assert members[BLAIR].remaining_added == 1.0


def test_first_snapshot_has_no_deltas(db_path: Path, cfg: AppConfig) -> None:
    put_snapshot(db_path, MON, [wi(1)])
    analysis = analyze(db_path, cfg)
    assert analysis.delta.previous_snapshot_date is None and not analysis.delta.new_items
    assert analysis.members[0].newly_assigned == []


# =========================================================================== persistence, dedup, digest


def test_evaluation_is_idempotent_and_keeps_alert_ids(db_path: Path, cfg: AppConfig) -> None:
    put_snapshot(db_path, MON, [wi(1, changed=changed_on("2026-11-20")), wi(2, target="2026-12-03")])
    first = evaluate_drift(cfg, db_path)
    with db.session(db_path) as conn:
        ids = {(a["alert_type"], a["work_item_id"]): a["id"] for a in db.list_drift_alerts(conn, MON)}
        # A Phase 3 alert type is owned by another pipeline and must survive re-evaluation.
        conn.execute(
            "INSERT INTO drift_alerts (snapshot_date, alert_type, severity, member_email, work_item_id, summary, "
            "details_json, created_at, updated_at) VALUES (?, 'focus_deviation', 'low', ?, 0, 's', '{}', 'x', 'x')",
            (MON, ALEX),
        )
    assert first.alert_count == len(ids) == 2  # stall on #1 (idle since 11-20), deadline on #2 (overdue)
    second = evaluate_drift(cfg, db_path)
    with db.session(db_path) as conn:
        again = {(a["alert_type"], a["work_item_id"]): a["id"] for a in db.list_drift_alerts(conn, MON)
                 if a["alert_type"] != "focus_deviation"}
        assert conn.execute("SELECT COUNT(*) FROM drift_alerts WHERE alert_type = 'focus_deviation'").fetchone()[0] == 1
    assert again == ids and second.alert_count == first.alert_count

    put_snapshot(db_path, MON, [wi(1, changed=changed_on(MON)), wi(2, target="2026-12-03")])  # item 1 moved
    evaluate_drift(cfg, db_path)
    with db.session(db_path) as conn:
        remaining = {(a["alert_type"], a["work_item_id"]): a["id"] for a in db.list_drift_alerts(conn, MON)}
    assert (ALERT_STALL, 1) not in remaining
    assert remaining[(ALERT_DEADLINE, 2)] == ids[(ALERT_DEADLINE, 2)]
    assert remaining[("focus_deviation", None)]


def test_duplicate_alert_keys_are_rejected(db_path: Path) -> None:
    alert = {"alert_type": ALERT_STALL, "severity": "medium", "member_email": ALEX, "work_item_id": 1,
             "summary": "s", "details": {}}
    with db.session(db_path) as conn:
        with pytest.raises(RuntimeError):
            db.upsert_drift_alerts(conn, MON, [alert], alert_types=[ALERT_STALL], now="x")
        with pytest.raises(ValueError), db.transaction(conn):
            db.upsert_drift_alerts(conn, MON, [alert, dict(alert)], alert_types=[ALERT_STALL], now="x")
        with pytest.raises(sqlite3.IntegrityError), db.transaction(conn):
            conn.execute(
                "INSERT INTO drift_alerts (snapshot_date, alert_type, severity, summary, details_json, created_at, "
                "updated_at) VALUES (?, 'made_up', 'low', 's', '{}', 'x', 'x')", (MON,),
            )


def test_evaluate_without_snapshot_fails_clearly(db_path: Path, cfg: AppConfig) -> None:
    with pytest.raises(NoSnapshotError, match="run an ADO sync first"):
        evaluate_drift(cfg, db_path)
    put_snapshot(db_path, MON, [wi(1)])
    with pytest.raises(NoSnapshotError, match="2026-12-01"):
        evaluate_drift(cfg, db_path, snapshot_date="2026-12-01")


def test_evaluation_failure_is_recorded(db_path: Path, cfg: AppConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    put_snapshot(db_path, MON, [wi(1)])

    def boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("template exploded")

    monkeypatch.setattr("app.services.delta_engine.render_html", boom)
    with pytest.raises(RuntimeError):
        evaluate_drift(cfg, db_path)
    with db.session(db_path) as conn:
        run = db.recent_runs(conn, "drift_eval", 1)[0]
        assert run["status"] == "failed" and "template exploded" in run["error"]
        assert db.list_drift_alerts(conn, MON) == [] and db.get_digest(conn) is None  # rolled back


def test_digest_markdown_escapes_ado_text(db_path: Path, cfg: AppConfig) -> None:
    put_snapshot(db_path, MON, [wi(1, title="Fix | *pipes* and [links]", changed=changed_on("2026-11-20"))])
    evaluate_drift(cfg, db_path)
    with db.session(db_path) as conn:
        digest = db.get_digest(conn)
    md = digest["markdown"]
    assert r"Fix \| \*pipes\* and \[links\]" in md
    assert render_markdown(digest["payload"]) == md
    assert "**1 alert** (1 high): 1 stall" in md and "Alex Alpha" in md


def test_digest_api_in_three_formats(db_path: Path, cfg: AppConfig, secrets) -> None:
    evil = "<script>alert(1)</script>"
    put_snapshot(db_path, "2026-12-04", [wi(1, changed=changed_on("2026-11-20"))])
    put_snapshot(db_path, MON, [
        wi(1, changed=changed_on("2026-11-20"), title=evil), wi(2, target="2026-12-03"), wi(3, email=None),
    ])
    app = create_app(config=cfg, secrets=secrets, db_path=str(db_path))
    with TestClient(app) as client:
        assert client.get("/api/digest/latest").status_code == 404
        res = client.post("/api/drift/evaluate")
        assert res.status_code == 200, res.text
        summary = res.json()
        assert summary["snapshot_date"] == MON and summary["previous_snapshot_date"] == "2026-12-04"
        assert summary["alerts_by_type"] == {ALERT_STALL: 1, ALERT_DEADLINE: 1}

        payload = client.get("/api/digest/latest").json()
        assert payload["digest_date"] == MON and payload["counts"]["alerts"] == 2
        assert payload["counts"]["unassigned_items"] == 1 and payload["counts"]["overdue"] == 1
        assert [m["email"] for m in payload["members"]] == [ALEX]
        assert {a["type"] for a in payload["members"][0]["alerts"]} == {ALERT_STALL, ALERT_DEADLINE}
        assert [n["id"] for n in payload["deltas"]["new_items"]] == [2, 3]

        md = client.get("/api/digest/latest?format=md")
        assert md.headers["content-type"].startswith("text/markdown")
        assert md.text.startswith(f"# Daily Lead Calibration Digest: {MON}")

        html = client.get("/api/digest/latest?format=html")
        assert html.headers["content-type"].startswith("text/html")
        assert "Daily Lead Calibration Digest" in html.text and evil not in html.text
        assert "&lt;script&gt;" in html.text

        assert client.get("/api/digest/latest?format=pdf").status_code == 422
        assert client.get("/api/drift/alerts/latest").json()["count"] == 2
        page = client.get("/").text
    assert evil not in page and "&lt;script&gt;" in page


def test_drift_api_errors(db_path: Path, cfg: AppConfig, secrets) -> None:
    with TestClient(create_app(config=cfg, secrets=secrets, db_path=str(db_path))) as client:
        res = client.post("/api/drift/evaluate")
        assert res.status_code == 409 and "ADO sync" in res.json()["detail"]
        assert client.post("/api/drift/evaluate?snapshot_date=not-a-date").status_code == 422
        assert client.get("/api/drift/alerts/latest").json() == {
            "snapshot_date": None, "evaluated": False, "count": 0, "alerts": []
        }


# =========================================================================== dashboard and items API


def test_dashboard_views_filters_and_freshness(db_path: Path, cfg: AppConfig, secrets) -> None:
    put_snapshot(db_path, MON, [wi(1, changed=changed_on("2026-11-20")), wi(2, target="2026-12-03"),
                                wi(3, email=None), wi(4, email=BLAIR, state="New")])
    with TestClient(create_app(config=cfg, secrets=secrets, db_path=str(db_path))) as client:
        page = client.get("/").text
        assert "Drift has not been evaluated" in page and 'role="tablist"' in page
        client.post("/api/drift/evaluate")
        page = client.get("/").text
        assert "Drift has not been evaluated" not in page and "re-synced" not in page
        # Filter row (one control per dimension) and sortable headers.
        for control in ('data-filter="q"', 'data-filter="state"', 'data-filter="type"', 'data-filter="assignee"',
                        'data-filter="horizon"', 'data-filter="alerts"'):
            assert control in page
        assert page.count('class="sort"') >= 9 and 'aria-sort="none"' in page
        assert 'data-alerts="stall"' in page and 'data-horizon="overdue"' in page
        # Workload meters, horizon bars and alerts render with icon + label.
        assert 'class="meters"' in page and 'class="bars"' in page and "Unassigned" in page
        assert "Deadline risk" in page and "Stall" in page and "#i-critical" in page
        assert 'href="#items?assignee=dev.alpha%40example.com"' in page

        put_snapshot(db_path, MON, [wi(1)])  # re-synced after evaluation
        assert "re-synced after the last drift evaluation" in client.get("/").text


def test_work_items_api_filters_and_sorting(db_path: Path, cfg: AppConfig, secrets) -> None:
    put_snapshot(db_path, MON, [
        wi(1, changed=changed_on("2026-11-20"), rw=8.0, title="Card tokenization"),
        wi(2, target="2026-12-03", rw=None), wi(3, email=None, target="2026-12-21"),
        wi(4, email=BLAIR, state="New", wit="Bug", rw=1.0),
    ])
    with TestClient(create_app(config=cfg, secrets=secrets, db_path=str(db_path))) as client:
        client.post("/api/drift/evaluate")

        def ids(query: str) -> list[int]:
            body = client.get(f"/api/work-items/latest?{query}").json()
            assert body["total"] == 4
            return [i["work_item_id"] for i in body["items"]]

        assert sorted(ids("")) == [1, 2, 3, 4]
        assert ids("assignee=unassigned") == [3]
        assert sorted(ids("assignee=DEV.ALPHA@example.com")) == [1, 2]
        assert ids("state=new") == [4] and ids("type=bug") == [4]
        assert sorted(ids("horizon=missing")) == [1, 4] and ids("horizon=overdue") == [2]
        assert ids("alert=stall") == [1] and ids("alert=deadline_risk") == [2]
        assert sorted(ids("alert=none")) == [3, 4] and sorted(ids("alert=any")) == [1, 2]
        assert ids("q=tokeniz") == [1]
        assert ids("sort=remaining&order=desc") == [1, 3, 4, 2]  # 8h, 4h, 1h, then no estimate last
        assert ids("sort=target") == [2, 3, 1, 4]
        assert ids("sort=idle&order=desc")[0] == 1
        item = client.get("/api/work-items/latest?q=tokeniz").json()["items"][0]
        assert item["insight"]["horizon"] == HZ_MISSING and item["insight"]["alerts"] == [ALERT_STALL]
        assert "search" not in item and "assignee_key" not in item
        assert client.get("/api/work-items/latest?sort=bogus").status_code == 422


def test_sort_keys_cover_the_api_literal() -> None:
    from typing import get_args

    assert set(dashboard.SORT_KEYS) == set(get_args(dashboard.SortKey))


# =========================================================================== end to end, CLI, migration


def test_two_day_pipeline_from_ado_sync(fake_ado: FakeAdo, app_config: AppConfig, secrets, db_path: Path) -> None:
    """Sync Monday, change the board, sync Tuesday, evaluate: deltas and alerts come from real snapshots."""
    monday = datetime(2026, 12, 7, 4, 30, tzinfo=UTC)
    run_ado_sync(app_config, secrets, db_path, now=monday)
    fake_ado.items[101]["fields"]["System.State"] = "Resolved"
    fake_ado.items[101]["fields"]["System.ChangedDate"] = "2026-12-08T03:00:00Z"
    fake_ado.items[102]["fields"]["Microsoft.VSTS.Scheduling.RemainingWork"] = 1
    fake_ado.items[102]["fields"]["System.ChangedDate"] = "2026-12-08T03:00:00Z"
    fake_ado.wiql_ids = [101, 102, 103, 104, 105, 106]  # 107 closed
    run_ado_sync(app_config, secrets, db_path, now=monday + timedelta(days=1))

    summary = evaluate_drift(app_config, db_path)
    assert summary.snapshot_date == "2026-12-08" and summary.previous_snapshot_date == MON
    with db.session(db_path) as conn:
        digest = db.get_digest(conn)["payload"]
        alerts = db.list_drift_alerts(conn, "2026-12-08")
    d = digest["deltas"]
    assert [(t["id"], t["to_state"]) for t in d["state_transitions"]] == [(101, "Resolved")]
    assert [(r["id"], r["change"]) for r in d["remaining_work_changes"]] == [(102, -3.0)]
    assert [r["id"] for r in d["removed_items"]] == [107]
    # Fixture items last changed 2026-12-04 (Fri): Mon + Tue idle = 2 < 3, so no stalls yet.
    assert not [a for a in alerts if a["alert_type"] == ALERT_STALL]
    # 104 is due Wed 12-09 (1 working day): a risk. 101 is now Resolved: Dev complete is reached, but its QA sign-off
    # (ADO's target date, Thu 12-10) is 2 working days away. 102 is due Sat 12-12 in IST (Wed, Thu, Fri = 3 working
    # days, outside the 2-day window) and 105 is due 12-18.
    deadline = {a["work_item_id"]: a for a in alerts if a["alert_type"] == ALERT_DEADLINE}
    assert set(deadline) == {101, 104}
    assert deadline[101]["summary"] == ("At risk in QA automation: QA sign-off is due 2026-12-10, in 2 working days; "
                                        "still Resolved")
    assert deadline[104]["member_email"] == "mobile.charlie@example.com" and deadline[104]["severity"] == "medium"
    # The excluded bot's item is never alerted or listed as a missing target date.
    assert all(a["member_email"] != "build.bot@example.com" for a in alerts)
    assert [i["id"] for i in digest["missing_target_dates"]] == [106, 103]


def test_cli_evaluate_drift(config_dict: dict[str, Any], tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    cfg_path = tmp_path / "lead-config.yaml"
    cfg_path.write_text(yaml.safe_dump(config_dict), encoding="utf-8")
    db_file = tmp_path / "cli.db"
    assert cli.main(["--config", str(cfg_path), "--db", str(db_file), "evaluate-drift"]) == 2
    assert "run an ADO sync first" in capsys.readouterr().err
    put_snapshot(db_file, MON, [wi(1, changed=changed_on("2026-11-20"))])
    assert cli.main(["--config", str(cfg_path), "--db", str(db_file), "evaluate-drift"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["alert_count"] == 1 and out["alerts_by_type"] == {ALERT_STALL: 1}
    assert cli.main(["--config", str(cfg_path), "--db", str(db_file), "evaluate-drift", "--date", MON,
                     "--markdown"]) == 0
    assert capsys.readouterr().out.startswith(f"# Daily Lead Calibration Digest: {MON}")


def test_migration_from_phase1_schema_keeps_snapshots(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    with db.session(path) as conn, db.transaction(conn):
        for statements in db.MIGRATIONS[:2]:
            for statement in statements:
                conn.execute(statement)
        conn.execute("PRAGMA user_version = 2")
    put_snapshot(path, MON, [wi(1)])
    assert db.init_db(path) == db.LATEST_SCHEMA_VERSION >= 3
    with db.session(path) as conn:
        assert db.list_work_items(conn, MON)[0]["work_item_id"] == 1
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"drift_alerts", "digests"} <= tables
