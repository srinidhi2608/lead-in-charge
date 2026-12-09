"""Overview settings: members marked inactive are hidden everywhere; each ADO state's stage is set on the dashboard.

Board: Monday 2026-12-07 (lead time zone Asia/Kolkata). Casey has moved to another team but still has two items under
the area path; a former member was on Friday's roster only.
"""

from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from app import db
from app.config import AppConfig, ConfigError, Secrets, parse_config
from app.services import dashboard
from app.services import delta_engine as de
from app.services import milestones as ms
from app.services import target_dates as td
from app.services import team_settings as ts
from app.services import weekly_report as wr
from app.services.notifier import run_notifier

from . import test_phase2_drift as d
from .test_phase2_drift import ALEX, BLAIR, MON, analyze, put_snapshot, wi
from .test_phase3_circleback_llm import _app
from .test_weekly_reports import put_standup

CASEY, FORMER = "dev.casey@example.com", "qa.former@example.com"
FRI = "2026-12-04"
NOW = "2026-12-07T05:00:00+00:00"


@pytest.fixture(autouse=True)
def _names(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(d.NAMES, CASEY, "Casey Charlie")
    monkeypatch.setitem(d.NAMES, FORMER, "Former Member")


@pytest.fixture
def cfg(config_dict: dict[str, Any]) -> AppConfig:
    return parse_config(config_dict)


def items() -> list[dict[str, Any]]:
    return [
        wi(1, target="2026-12-04"),                                     # Alex, Dev, QA sign-off passed: late
        wi(2, state="Peer Review", target="2026-12-08"),               # Alex, Dev, at risk
        wi(3, state="Ready for QA", email=BLAIR, target="2026-12-04"),  # Blair: Dev until the dashboard says QA
        wi(4, email=CASEY, target="2026-12-01"),                        # Casey (moved team), late
        wi(5, state="Ready for QA", email=CASEY, title="Tax <b>rounding</b>"),
    ]


@pytest.fixture
def board(db_path: Path) -> Path:
    put_snapshot(db_path, FRI, [*items(), wi(6, email=FORMER)])
    put_snapshot(db_path, MON, items())
    return db_path


def mark(db_path: Path, cfg: AppConfig, changes: dict[str, bool]) -> dict[str, Any]:
    with db.session(db_path) as conn:
        return ts.save_members(conn, cfg, changes, now=NOW)


def pick(db_path: Path, cfg: AppConfig, stages: dict[str, str]) -> dict[str, Any]:
    with db.session(db_path) as conn:
        return ts.save_stages(conn, cfg, stages, now=NOW)


# =========================================================================== stages: configuration


def test_stage_states_are_written_in_stage_terms(config_dict: dict[str, Any]) -> None:
    default = parse_config(config_dict).ado.stage_states
    assert (default.dev, default.qa_automation, default.qa_signoff, default.signed_off) == ([], ["Resolved"], [], [])
    ado = {**config_dict["ado"], "stage_states": {"dev": ["Active", "Peer Review"], "qa_automation": ["Ready for QA"],
                                                 "signed_off": ["Signed Off"]}}
    states = parse_config({**config_dict, "ado": ado}).ado.stage_states
    assert states.qa_automation == ["Ready for QA"] and states.qa_signoff == []  # nothing else is assumed
    stage_map = ms.StageMap.build(states)
    assert [stage_map.stage(s) for s in ("peer review", "READY FOR QA", "Resolved", "Signed Off")] == [
        "dev", "qa_automation", "dev", "signed_off"]
    # The older milestone form is still read: "shows Dev complete" means the item is in QA automation.
    older = {**config_dict["ado"], "milestone_states": {"dev_complete": ["Ready for QA"], "qa_signoff": ["Done QA"]}}
    states = parse_config({**config_dict, "ado": older}).ado.stage_states
    assert (states.qa_automation, states.qa_signoff, states.signed_off) == (["Ready for QA"], [], ["Done QA"])


@pytest.mark.parametrize(("ado", "message"), [
    ({"stage_states": {"dev": ["Active"]}, "milestone_states": {"dev_complete": ["Resolved"]}},
     "keep stage_states only"),
    ({"stage_states": {"dev": ["Resolved"], "qa_signoff": ["resolved "]}},
     "'resolved' is listed for both dev and qa_signoff"),
    ({"stage_states": {"qa_automation": [" "]}}, "ado.stage_states.qa_automation has an empty state name"),
    ({"stage_states": {"in_review": ["Peer Review"]}}, "in_review"),
])
def test_stage_states_that_make_no_sense_are_refused(config_dict: dict[str, Any], ado: dict[str, Any],
                                                      message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        parse_config({**config_dict, "ado": {**config_dict["ado"], **ado}})


# =========================================================================== stages: set on the dashboard


def test_a_stage_picked_on_the_dashboard_wins_over_the_yaml(board: Path, cfg: AppConfig) -> None:
    assert analyze(board, cfg).insights[3].stage == "dev"  # "Ready for QA" is not in the YAML
    result = pick(board, cfg, {"Ready for QA": "qa_automation", "resolved": "qa_signoff"})
    assert result == {"set": ["Ready for QA", "resolved"], "back_to_yaml": [], "changed": True}
    with db.session(board) as conn:
        stage_map = ms.load_stage_map(conn, cfg)
        view = ts.stages_view(conn, cfg)
    assert (stage_map.stage("READY FOR QA"), stage_map.source("ready for qa")) == ("qa_automation", "dashboard")
    assert (stage_map.stage("Resolved"), stage_map.yaml_stage("Resolved")) == ("qa_signoff", "qa_automation")
    rows = {r["state"]: (r["items"], r["stage"], r["source_label"]) for r in view["rows"]}
    assert rows == {"Active": (2, "dev", "Not listed: Dev"), "Peer Review": (1, "dev", "Not listed: Dev"),
                    "Ready for QA": (2, "qa_automation", "Set here"), "Resolved": (0, "qa_signoff", "Set here")}
    assert not view["all_dev"]

    analysis = analyze(board, cfg)
    assert analysis.insights[3].stage == "qa_automation"
    risk = next(a for a in analysis.alerts if a.work_item_id == 3)
    assert risk.summary.startswith("Drifting in QA automation")

    # Picking the YAML's own stage again removes the dashboard entry; picking the same stage again changes nothing.
    assert pick(board, cfg, {"Resolved": "qa_automation"}) == {"set": [], "back_to_yaml": ["Resolved"],
                                                               "changed": True}
    assert pick(board, cfg, {"ready for qa": "qa_automation"})["changed"] is False
    with db.session(board) as conn:
        assert list(db.state_stages(conn)) == ["ready for qa"]


def test_every_state_in_dev_is_flagged(board: Path, cfg: AppConfig) -> None:
    with db.session(board) as conn:
        assert ts.stages_view(conn, cfg)["all_dev"]


@pytest.mark.parametrize(("stages", "message"), [
    ({"Ready for QA": "testing"}, "Unknown stage 'testing'"),
    ({"  ": "dev"}, "State names must be 1 to 100 characters long"),
    ({"x" * 101: "dev"}, "State names must be 1 to 100 characters long"),
])
def test_stage_changes_are_checked(board: Path, cfg: AppConfig, stages: dict[str, str], message: str) -> None:
    with pytest.raises(ts.SettingsError, match=message):
        pick(board, cfg, stages)
    with db.session(board) as conn:
        assert db.state_stages(conn) == {}


# =========================================================================== members


def test_members_marked_inactive_are_hidden_everywhere_and_come_back(board: Path, cfg: AppConfig) -> None:
    put_standup(board, "m-mon", MON, {ALEX: {"items": {1: "Retry fix merged"}},
                                      CASEY: {"items": {4: "Invoice cleanup"}, "blockers": ["Waiting on finance"]}})
    with db.session(board) as conn, db.transaction(conn):  # an alert the standup reconciler owns
        db.upsert_drift_alerts(conn, MON, [{"alert_type": "focus_deviation", "severity": "medium",
                                            "member_email": CASEY, "work_item_id": None, "summary": "Off-board"}],
                               alert_types=de.STANDUP_ALERT_TYPES, now=NOW)
    de.evaluate_drift(cfg, board)
    with db.session(board) as conn:
        assert {a["member_email"] for a in db.list_drift_alerts(conn, MON)} == {ALEX, BLAIR, CASEY}

    assert mark(board, cfg, {"Dev.Casey@Example.com": False}) == {"activated": [], "deactivated": [CASEY],
                                                                   "inactive": 1}
    de.evaluate_drift(cfg, board)

    analysis = analyze(board, cfg)
    assert sorted(analysis.insights) == [1, 2, 3] and [m.email for m in analysis.members] == [ALEX, BLAIR]
    assert (analysis.inactive_item_ids, analysis.inactive_members) == ([4, 5], [CASEY])
    assert [r["id"] for r in analysis.delta.removed_items] == [6]  # Casey's are hidden on both days, not "left"
    with db.session(board) as conn:
        alerts = db.list_drift_alerts(conn, MON)
        stored = conn.execute("SELECT COUNT(*) FROM drift_alerts WHERE member_email = ?", (CASEY,)).fetchone()[0]
        view = dashboard.build_view(conn, cfg, MON)
        standups = dashboard.standups_view(conn, cfg, today=date.fromisoformat(MON), snapshot_date=MON)
        offered = wr.list_members(conn, cfg)
        everyone = wr.list_members(conn, cfg, include_inactive=True)
        sheet = td.export_rows(conn, cfg, MON)
        members = ts.members_view(conn, cfg)
        assert wr.resolve_member(conn, cfg, CASEY) == CASEY  # a summary can still be built by email
    assert CASEY not in {a["member_email"] for a in alerts}
    assert stored == 1  # the standup alert stays stored, only hidden; drift alerts no longer apply
    assert [r["work_item_id"] for r in view["items"]] == [1, 3, 2]
    assert view["kpis"][1]["sub"] == "2 Dev · 1 inactive hidden"
    assert (view["inactive_item_count"], view["inactive_member_count"]) == (2, 1)
    assert [r["member_email"] for r in standups["rows"]] == [ALEX]
    assert CASEY not in {m["email"] for m in offered}
    assert {m["email"]: m["active"] for m in everyone}[CASEY] is False
    assert [r["work_item_id"] for r in sheet] == [1, 2, 3]
    casey = next(r for r in members["board"] if r["email"] == CASEY)
    assert (casey["active"], casey["items"], casey["inactive_since"]) == (False, 2, "2026-12-07")
    assert (members["active"], members["inactive"], members["hidden_items"]) == (2, 1, 2)
    assert [r["email"] for r in members["earlier"]] == [FORMER]

    summary = run_notifier(cfg, Secrets(_env_file=None), board, dry_run=True)
    with db.session(board) as conn:
        recipients = {n["recipient_email"] for n in db.list_notifications(conn)}
    assert summary.status == "success" and ALEX in recipients and CASEY not in recipients

    # Marking them active again brings everything back; the first date is kept while they stay inactive.
    assert mark(board, cfg, {CASEY: False})["deactivated"] == []
    assert mark(board, cfg, {CASEY: True})["activated"] == [CASEY]
    de.evaluate_drift(cfg, board)
    with db.session(board) as conn:
        assert CASEY in {a["member_email"] for a in db.list_drift_alerts(conn, MON)}
    assert sorted(analyze(board, cfg).insights) == [1, 2, 3, 4, 5]


def test_only_listed_members_can_be_changed(board: Path, cfg: AppConfig) -> None:
    with pytest.raises(ts.SettingsError, match="Not a team member on the dashboard: someone@example.com"):
        mark(board, cfg, {"someone@example.com": False})
    with pytest.raises(ts.SettingsError, match="build.bot@example.com"):  # excluded identities are not members
        mark(board, cfg, {"build.bot@example.com": False})
    # An earlier member (off the board now) can be hidden from weekly summaries too.
    assert mark(board, cfg, {FORMER: False})["deactivated"] == [FORMER]
    with db.session(board) as conn:
        assert FORMER not in {m["email"] for m in wr.list_members(conn, cfg)}
        assert db.inactive_members(conn) == {FORMER: NOW}


# =========================================================================== routes and page


def test_settings_routes(board: Path, cfg: AppConfig) -> None:
    de.evaluate_drift(cfg, board)
    with _app(cfg, board) as client:
        members = client.get("/api/settings/members").json()
        assert [m["email"] for m in members["board"]] == [ALEX, BLAIR, CASEY]
        saved = client.post("/api/settings/members", json={"changes": {CASEY: False}})
        assert saved.status_code == 200, saved.text
        assert saved.json()["deactivated"] == [CASEY] and saved.json()["drift"]["snapshot_date"] == MON
        alerts = client.get("/api/drift/alerts/latest").json()["alerts"]
        assert alerts and CASEY not in {a["member_email"] for a in alerts}
        items = client.get("/api/work-items/latest").json()
        assert [i["work_item_id"] for i in items["items"]] == [1, 3, 2]
        roster = client.get("/api/roster/latest").json()["members"]
        assert {m["email"]: m["active"] for m in roster} == {ALEX: True, BLAIR: True, CASEY: False}

        assert client.post("/api/settings/members", json={"changes": {"x@example.com": True}}).status_code == 400
        assert client.post("/api/settings/members", json={"changes": {}}).status_code == 422
        assert client.post("/api/settings/members", json={"changes": {CASEY: True}, "extra": 1}).status_code == 422
        refused = client.post("/api/settings/members", json={"changes": {CASEY: True}},
                              headers={"Sec-Fetch-Site": "cross-site"})
        assert refused.status_code == 403  # the cross-site guard covers the new POST routes

        stages = client.post("/api/settings/stages", json={"stages": {"Ready for QA": "qa_automation"}})
        assert stages.status_code == 200 and stages.json()["set"] == ["Ready for QA"]
        assert stages.json()["drift"]["snapshot_date"] == MON
        assert client.post("/api/settings/stages", json={"stages": {"Ready for QA": "uat"}}).status_code == 400
        rows = {r["state"]: r["stage"] for r in client.get("/api/settings/stages").json()["rows"]}
        assert rows["Ready for QA"] == "qa_automation"
        item = next(i for i in client.get("/api/work-items/latest").json()["items"] if i["work_item_id"] == 3)
        assert item["insight"]["stage"] == "qa_automation"

        html = client.get("/").text
        page = client.get("/reports/weekly", params={"member": CASEY, "week": MON})
    assert "<h2>Active team members</h2>" in html and "<h2>Workflow states and stages</h2>" in html
    assert f'data-email="{CASEY}" data-was="false">' in html and f'data-email="{ALEX}" data-was="true" checked>' in html
    assert '<select data-state="Ready for QA" data-was="qa_automation" aria-label="Stage for Ready for QA">' in html
    assert '<option value="qa_automation" selected>QA automation</option>' in html
    assert "1 member marked inactive is hidden here and on every tab, with 2 work items." in " ".join(html.split())
    assert page.status_code == 200 and "Casey Charlie (inactive)</option>" in page.text


def test_state_names_from_ado_are_escaped(db_path: Path, cfg: AppConfig) -> None:
    put_snapshot(db_path, MON, [wi(1, state='Ready "<b>QA</b>"')])
    with _app(cfg, db_path) as client:
        html = client.get("/").text
    assert "<b>QA</b>" not in html
    assert 'data-state="Ready &#34;&lt;b&gt;QA&lt;/b&gt;&#34;"' in html


def test_migration_9_adds_the_settings_tables(tmp_path: Path) -> None:
    path = tmp_path / "v8.db"
    conn = sqlite3.connect(path)
    for statements in db.MIGRATIONS[:8]:
        for statement in statements:
            conn.execute(statement)
    conn.execute("PRAGMA user_version = 8")
    conn.commit()
    conn.close()
    assert db.init_db(path) == db.LATEST_SCHEMA_VERSION >= 9
    with db.session(path) as conn:
        tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {"inactive_members", "state_stages"} <= tables
        with pytest.raises(sqlite3.IntegrityError), db.transaction(conn):
            conn.execute("INSERT INTO state_stages VALUES ('x', 'X', 'uat', ?)", (NOW,))
