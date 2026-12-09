"""Delivery stages: Dev complete, QA automation and QA sign-off dates against the stage each item is in.

The stage comes only from the ADO state (``ado.milestone_states``); the dates come from the lead's sheet, with ADO's
own target date as the QA sign-off fallback. Snapshot: Monday 2026-12-07, lead time zone Asia/Kolkata.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app import db
from app.config import AppConfig, ConfigError, MilestoneStatesConfig, Secrets, StageStatesConfig, parse_config
from app.services import delta_engine as de
from app.services import milestones as ms
from app.services.notifier import run_notifier

from .test_phase2_drift import ALEX, MON, analyze, put_snapshot, wi
from .test_phase3_circleback_llm import _app

STATES = {"dev_complete": ["Resolved", "Ready for QA"], "qa_automation": ["Automation Done"],
          "qa_signoff": ["Signed Off"]}


@pytest.fixture
def cfg(config_dict: dict[str, Any]) -> AppConfig:
    return parse_config({**config_dict, "ado": {**config_dict["ado"], "milestone_states": STATES}})


def plan(db_path: Path, dates: dict[int, dict[str, str]]) -> None:
    """Store sheet dates as an upload would: ``{work item: {milestone: date}}``."""
    with db.session(db_path) as conn, db.transaction(conn):
        db.save_milestone_dates(conn, set_dates={(wid, m): d for wid, ms_ in dates.items() for m, d in ms_.items()},
                                clear=(), source="plan.csv", now="2026-12-07T04:00:00+00:00")


@pytest.fixture
def board(db_path: Path) -> Path:
    put_snapshot(db_path, MON, [
        wi(1),                                  # Dev: Dev complete passed on Friday
        wi(2, state="Ready for QA"),            # QA automation: automation and sign-off both passed
        wi(3, state="Automation Done"),         # QA sign-off: due tomorrow
        wi(4, state="Signed Off"),              # signed off: its dates no longer matter
        wi(5),                                  # Dev, on track
        wi(6, state="New"),                     # Dev, nothing planned
        wi(7, state="Resolved"),                # QA automation, nothing planned for the stages ahead
    ])
    plan(db_path, {
        1: {"dev_complete": "2026-12-04", "qa_automation": "2026-12-09", "qa_signoff": "2026-12-11"},
        2: {"dev_complete": "2026-12-01", "qa_automation": "2026-12-03", "qa_signoff": "2026-12-04"},
        3: {"qa_signoff": "2026-12-08"},
        4: {"dev_complete": "2026-11-20", "qa_automation": "2026-11-25", "qa_signoff": "2026-11-30"},
        5: {"dev_complete": "2026-12-21"},
        7: {"dev_complete": "2026-12-04"},
    })
    return db_path


# =========================================================================== configuration


def test_states_map_to_milestones_and_later_ones_imply_earlier_ones() -> None:
    # The older milestone form still reads: a state that shows a milestone puts the item in the next stage.
    states = ms.StageMap.build(StageStatesConfig.from_milestones(MilestoneStatesConfig(**STATES)))
    assert [ms.milestones_reached(s, states) for s in ("New", "Active", " resolved ", "READY FOR QA",
                                                       "Automation Done", "Signed Off")] == [0, 0, 1, 1, 2, 3]
    assert [ms.item_stage(s, states) for s in ("Active", "Resolved", "Automation Done", "Signed Off")] == [
        "dev", "qa_automation", "qa_signoff", "signed_off"]
    defaults = MilestoneStatesConfig()
    assert (defaults.dev_complete, defaults.qa_automation, defaults.qa_signoff) == (["Resolved"], [], [])


def test_a_state_listed_for_two_milestones_is_refused(config_dict: dict[str, Any]) -> None:
    broken = {**config_dict, "ado": {**config_dict["ado"], "milestone_states": {
        "dev_complete": ["Resolved"], "qa_signoff": ["resolved"]}}}
    with pytest.raises(ConfigError, match="'resolved' is listed for both dev_complete and qa_signoff"):
        parse_config(broken)


# =========================================================================== stage drift


def test_each_item_is_checked_in_its_own_stage(board: Path, cfg: AppConfig) -> None:
    analysis = analyze(board, cfg)
    stage = {wid: (i.stage, i.stage_status) for wid, i in analysis.insights.items()}
    assert stage == {
        1: ("dev", "late"), 2: ("qa_automation", "late"), 3: ("qa_signoff", "at_risk"), 4: ("signed_off", "done"),
        5: ("dev", "on_track"), 6: ("dev", "no_date"), 7: ("qa_automation", "no_date"),
    }
    assert [(c.key, c.status, c.working_days) for c in analysis.insights[2].milestones] == [
        ("dev_complete", "reached", None), ("qa_automation", "late", -2), ("qa_signoff", "late", -1)]
    assert [c.status for c in analysis.insights[4].milestones] == ["reached"] * 3

    risks = {a.work_item_id: a for a in analysis.alerts if a.alert_type == de.ALERT_DEADLINE}
    assert {wid: a.severity for wid, a in risks.items()} == {1: "high", 2: "high", 3: "medium"}
    assert risks[1].summary == "Drifting in Dev: Dev complete was due 2026-12-04, 1 working day ago; still Active"
    assert risks[2].summary == ("Drifting in QA automation: QA automation was due 2026-12-03, 2 working days ago; "
                                "QA sign-off (2026-12-04) has passed too; still Ready for QA")
    assert risks[3].summary == ("At risk in QA sign-off: QA sign-off is due 2026-12-08, in 1 working day; "
                                "still Automation Done")
    assert risks[2].details | {"title": None} == {
        "title": None, "state": "Ready for QA", "stage": "qa_automation", "stage_label": "QA automation",
        "milestone": "qa_automation", "milestone_label": "QA automation", "target_date": "2026-12-03",
        "target_date_field": "Manual", "working_days_to_target": -2, "overdue": True,
        "late_milestones": ["qa_automation", "qa_signoff"], "deadline_warning_days": 2,
    }
    assert all(a.member_email == ALEX for a in risks.values())

    summary = {row["stage"]: row for row in de.stage_summary(analysis.insights.values())}
    assert {k: (r["items"], r["late"], r["at_risk"], r["on_track"], r["no_date"]) for k, r in summary.items()} == {
        "dev": (3, 1, 0, 1, 1), "qa_automation": (2, 1, 0, 0, 1), "qa_signoff": (1, 0, 1, 0, 0),
        "signed_off": (1, 0, 0, 0, 0)}


def test_ado_target_date_is_the_sign_off_fallback(db_path: Path, cfg: AppConfig) -> None:
    put_snapshot(db_path, MON, [wi(1, state="Automation Done", target="2026-12-03")])
    analysis = analyze(db_path, cfg)
    check = analysis.insights[1].milestones[2]
    assert (check.key, check.date, check.source, check.status) == (
        "qa_signoff", "2026-12-03", "Microsoft.VSTS.Scheduling.TargetDate", "late")
    plan(db_path, {1: {"qa_signoff": "2026-12-18"}})  # the sheet's date wins
    check = analyze(db_path, cfg).insights[1].milestones[2]
    assert (check.date, check.source, check.status) == ("2026-12-18", "Manual", "on_track")


def test_the_digest_reports_drift_by_stage(board: Path, cfg: AppConfig) -> None:
    de.evaluate_drift(cfg, board)
    with db.session(board) as conn:
        digest = db.get_digest(conn)
    payload = digest["payload"]
    assert (payload["counts"]["late"], payload["counts"]["at_risk"]) == (2, 1)
    assert [r["stage"] for r in payload["stages"]] == ["dev", "qa_automation", "qa_signoff", "signed_off"]
    line = "2 late (Dev 1 · QA automation 1) · 1 at risk (QA sign-off 1)"
    assert f"**Stage drift**: {line}" in digest["markdown"]
    assert f"<b>Stage drift:</b> {line}" in digest["html"] and "Late in a stage" in digest["html"]


def test_check_ins_name_the_stage(board: Path, cfg: AppConfig) -> None:
    de.evaluate_drift(cfg, board)
    summary = run_notifier(cfg, Secrets(_env_file=None), board, dry_run=True)
    with db.session(board) as conn:
        previews = [n for n in db.list_notifications(conn) if n["recipient_email"] == ALEX]
    assert summary.status == "success" and previews
    assert "Drifting in QA automation: QA automation was due 2026-12-03" in previews[0]["body"]


# =========================================================================== dashboard and API


def test_dashboard_shows_the_stage_drift(board: Path, cfg: AppConfig) -> None:
    de.evaluate_drift(cfg, board)
    with _app(cfg, board) as client:
        html = client.get("/").text
        api = client.get("/api/work-items/latest", params={"stage": "qa_automation", "drift": "late"}).json()
        by_stage = client.get("/api/work-items/latest", params={"sort": "stage"}).json()
    flat = " ".join(html.split())
    assert "<h2>Stage drift</h2>" in html
    assert '<a href="#items?stage=dev&amp;drift=late" aria-label="Dev: 1 late">1</a>' in html
    assert '<a href="#items?stage=qa_signoff&amp;drift=at_risk" aria-label="QA sign-off: 1 at risk">1</a>' in html
    assert 'data-stage="signed_off" data-drift="done"' in html
    assert '<option value="signed_off">Signed off</option>' in html
    assert '<select data-filter="drift" aria-label="Stage drift">' in html
    assert "Late in a stage" in html and "Dev 1 · QA automation 1 · 1 more at risk" in flat
    # Every coloured status ships with an icon and a label.
    late = '<svg class="ic st-critical" aria-hidden="true"><use href="#i-critical"/></svg>Late</span>'
    assert f'<span class="sev st-critical">{late}' in html
    assert "2 working days late" in html and "in 1 working day" in html
    assert [i["work_item_id"] for i in api["items"]] == [2]
    assert api["items"][0]["insight"]["stage_label"] == "QA automation"
    assert [i["insight"]["stage"] for i in by_stage["items"]][:3] == ["dev"] * 3
    assert [i["work_item_id"] for i in by_stage["items"]][:3] == [1, 6, 5]  # late, no date, on track
