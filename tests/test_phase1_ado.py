"""Phase 1: ADO Area Path discovery, roster merge, role inference, target dates, idempotent snapshots."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app import cli, db
from app.clients.ado_client import (
    AdoApiError,
    AdoAuthError,
    AdoClient,
    AdoConfigurationError,
    AdoIdentity,
    AdoReadOnlyViolation,
    AdoTeam,
    area_value_matches,
    build_active_items_wiql,
)
from app.config import RoleInferenceConfig, Secrets
from app.main import create_app
from app.services.sync_service import (
    WorkItemRecord,
    build_roster,
    infer_role,
    is_excluded,
    parse_identity,
    resolve_target_date,
    run_ado_sync,
)

from .conftest import ADO_ORG_URL, ADO_PROJECT_URL, TEST_PAT, FakeAdo

# 2026-12-07 10:00 IST (Monday); snapshot dates are computed in the lead's time zone (Asia/Kolkata).
NOW = datetime(2026, 12, 7, 4, 30, tzinfo=UTC)
SNAPSHOT = "2026-12-07"


def make_client(page_size: int = 100, sleeps: list[float] | None = None) -> AdoClient:
    return AdoClient(
        "contoso-test",
        "Payments Platform",
        TEST_PAT,
        page_size=page_size,
        sleep=(sleeps.append if sleeps is not None else (lambda _s: None)),
    )


def record(wid: int = 1, wit: str = "Task", activity: str | None = None, email: str | None = "a@example.com",
           **kw) -> WorkItemRecord:
    base = dict(
        work_item_id=wid, title=f"Item {wid}", work_item_type=wit, state="Active", assigned_to_email=email,
        assigned_to_name=email, area_path=None, iteration_path=None, activity=activity, remaining_work=None,
        original_estimate=None, completed_work=None, story_points=None, priority=None, target_date=None,
        target_date_field=None, changed_date=None, created_date=None,
    )
    base.update(kw)
    return WorkItemRecord(**base)


# =========================================================================== ADO client


def test_list_teams_paginates_with_top_and_skip(fake_ado: FakeAdo) -> None:
    with make_client(page_size=2) as client:
        teams = client.list_teams()
    assert [t["id"] for t in teams] == ["team-checkout", "team-mobile", "team-ledger", "team-root", "team-legacy"]
    params = [call.request.url.params for call in fake_ado.teams_route.calls]
    assert [(p["$top"], p["$skip"]) for p in params] == [("2", "0"), ("2", "2"), ("2", "4")]
    assert all(p["api-version"] == "7.1" for p in params)


@pytest.mark.parametrize(
    ("include_sub_areas", "expected"),
    [(True, ["Checkout Squad", "Checkout Mobile"]), (False, ["Checkout Squad"])],
)
def test_discover_teams_by_area_path(fake_ado: FakeAdo, include_sub_areas: bool, expected: list[str]) -> None:
    with make_client() as client:
        teams = client.discover_teams("Payments Platform\\Checkout", include_sub_areas=include_sub_areas)
    assert [t.name for t in teams] == expected
    # Ancestor (project root), sibling (Ledger) and prefix look-alike (Checkout-Legacy) never match.
    assert "Payments Platform Team" not in [t.name for t in teams]
    assert "Checkout-Legacy" not in [t.name for t in teams]


def test_area_value_matching_rules() -> None:
    area = "Payments Platform\\Checkout"
    assert area_value_matches("payments platform\\CHECKOUT", area, include_sub_areas=False)
    assert area_value_matches("Payments Platform\\Checkout\\Mobile\\iOS", area, include_sub_areas=True)
    assert not area_value_matches("Payments Platform\\Checkout\\Mobile", area, include_sub_areas=False)
    assert not area_value_matches("Payments Platform\\Checkout-Legacy", area, include_sub_areas=True)
    assert not area_value_matches("Payments Platform", area, include_sub_areas=True)


def test_list_team_members_pages_and_skips_groups(fake_ado: FakeAdo) -> None:
    with make_client(page_size=2) as client:
        members = client.list_team_members("team-checkout")
    assert [m.email for m in members] == ["dev.alpha@example.com", "qa.bravo@example.com", "build.bot@example.com"]
    assert len(fake_ado.members_route.calls) == 3  # 2 + 2 + empty page


def test_wiql_query_construction() -> None:
    q = build_active_items_wiql("Proj\\O'Brien Team", include_sub_areas=True,
                                closed_states=["Closed", "Won't Fix"], work_item_types=["Task", "Bug"])
    assert "[System.TeamProject] = @project" in q
    assert "[System.AreaPath] UNDER 'Proj\\O''Brien Team'" in q
    assert "[System.State] NOT IN ('Closed', 'Won''t Fix')" in q
    assert "[System.WorkItemType] IN ('Task', 'Bug')" in q
    exact = build_active_items_wiql("Proj\\Team", include_sub_areas=False, closed_states=[])
    assert "[System.AreaPath] = 'Proj\\Team'" in exact and "NOT IN" not in exact and "WorkItemType" not in exact


def test_query_active_ids_posts_wiql(fake_ado: FakeAdo) -> None:
    with make_client() as client:
        ids = client.query_active_ids("Payments Platform\\Checkout", include_sub_areas=True,
                                      closed_states=["Closed", "Done", "Removed"])
    assert ids == [101, 102, 103, 104, 105, 106, 107]
    request = fake_ado.wiql_route.calls.last.request
    assert request.url.params["$top"] == str(AdoClient.WIQL_MAX_RESULTS)
    assert "UNDER 'Payments Platform\\Checkout'" in json.loads(request.content)["query"]


def test_workitemsbatch_chunks_of_200(fake_ado: FakeAdo) -> None:
    ids = list(range(1, 451))
    with make_client() as client:
        items = client.get_work_items(ids, ["System.Title", "System.Title", "System.State"])
    assert len(items) == 450
    assert [len(b["ids"]) for b in fake_ado.batch_bodies] == [200, 200, 50]
    assert all(b["errorPolicy"] == "omit" for b in fake_ado.batch_bodies)
    assert fake_ado.batch_bodies[0]["fields"] == ["System.Title", "System.State"]  # de-duplicated


def test_workitemsbatch_unknown_field_falls_back_to_all_fields(fake_ado: FakeAdo) -> None:
    fake_ado.reject_fields_once = True
    with make_client() as client:
        items = client.get_work_items(list(range(1, 251)), ["System.Title", "Custom.DoesNotExist"])
    assert len(items) == 250
    assert ["fields" in b for b in fake_ado.batch_bodies] == [True, False, False]


def test_retry_honours_retry_after_on_429(respx_router: respx.MockRouter) -> None:
    route = respx_router.get(f"{ADO_ORG_URL}/_apis/projects/Payments%20Platform/teams").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "2"}, json={"message": "throttled"}),
            httpx.Response(200, json={"count": 0, "value": []}),
        ]
    )
    sleeps: list[float] = []
    with make_client(sleeps=sleeps) as client:
        assert client.list_teams() == []
    assert sleeps == [2.0]
    assert route.call_count == 2


def test_auth_failures_raise_clear_errors(respx_router: respx.MockRouter) -> None:
    route = respx_router.get(f"{ADO_ORG_URL}/_apis/projects/Payments%20Platform/teams")
    route.mock(return_value=httpx.Response(401, text="Unauthorized"))
    with make_client() as client, pytest.raises(AdoAuthError, match="Project and Team \\(Read\\)") as exc:
        client.list_teams()
    assert TEST_PAT not in str(exc.value)
    # ADO's classic failure mode: 203 + an HTML sign-in page.
    route.mock(return_value=httpx.Response(203, html="<html>Sign in</html>"))
    with make_client() as client, pytest.raises(AdoAuthError):
        client.list_teams()
    route.mock(return_value=httpx.Response(404, json={"message": "TF200016: project not found"}))
    with make_client() as client, pytest.raises(AdoApiError, match="TF200016"):
        client.list_teams()


def test_missing_pat_is_refused() -> None:
    with pytest.raises(AdoConfigurationError, match="ADO_PAT"):
        AdoClient("org", "proj", None)
    with pytest.raises(AdoConfigurationError):
        AdoClient("org", "proj", "")


@pytest.mark.parametrize(
    ("method", "url"),
    [
        ("PATCH", f"{ADO_PROJECT_URL}/_apis/wit/workitems/101"),
        ("POST", f"{ADO_PROJECT_URL}/_apis/wit/workitems/$Task"),
        ("DELETE", f"{ADO_PROJECT_URL}/_apis/wit/workitems/101"),
        ("GET", f"{ADO_PROJECT_URL}/team-checkout/_apis/work/teamsettings/iterations/it-1/capacities"),
    ],
)
def test_read_only_guard_blocks_writes_and_capacity(method: str, url: str) -> None:
    with make_client() as client, pytest.raises(AdoReadOnlyViolation):
        client._send(method, url)


# =========================================================================== mapping helpers


def test_parse_identity_variants() -> None:
    assert parse_identity({"displayName": "Alex Alpha", "uniqueName": "Dev.Alpha@Example.com"}) == (
        "dev.alpha@example.com", "Alex Alpha")
    assert parse_identity("Blair Bravo <QA.Bravo@example.com>") == ("qa.bravo@example.com", "Blair Bravo")
    assert parse_identity("plain@example.com") == ("plain@example.com", "plain@example.com")
    assert parse_identity({"displayName": "Svc", "uniqueName": "DOMAIN\\svc"}) == (None, "Svc")
    assert parse_identity(None) == (None, None)


def test_resolve_target_date_fallback_order_and_timezone() -> None:
    tz = ZoneInfo("Asia/Kolkata")
    order = ["Microsoft.VSTS.Scheduling.TargetDate", "Microsoft.VSTS.Scheduling.DueDate", "Custom.Committed"]
    # UTC instant of local midnight on Dec 12 IST → Dec 12, from the second field.
    assert resolve_target_date({"Microsoft.VSTS.Scheduling.TargetDate": "",
                                "Microsoft.VSTS.Scheduling.DueDate": "2026-12-11T18:30:00Z"}, order, tz) == (
        "2026-12-12", "Microsoft.VSTS.Scheduling.DueDate")
    assert resolve_target_date({"Custom.Committed": "2026-12-20"}, order, tz) == ("2026-12-20", "Custom.Committed")
    assert resolve_target_date({"Microsoft.VSTS.Scheduling.TargetDate": "not-a-date"}, order, tz) == (None, None)
    assert resolve_target_date({}, order, tz) == (None, None)


def test_infer_role_votes() -> None:
    rules = RoleInferenceConfig()
    assert infer_role([record(activity="Development"), record(activity="Testing", wit="Task"),
                       record(activity="Design")], rules) == "Dev"
    assert infer_role([record(activity="testing"), record(wit="Test Case")], rules) == "QA"
    assert infer_role([record(activity="Testing", wit="User Story")], rules) == "QA"  # Activity beats WIT
    assert infer_role([record(wit="User Story")], rules) == "Dev"  # WIT fallback
    assert infer_role([record(activity="Development"), record(activity="Testing")], rules) == "Member"  # tie
    assert infer_role([record(wit="Bug")], rules) == "Member"  # no signal
    assert infer_role([], rules) == "Member"


def test_exclusion_exact_and_glob_case_insensitive() -> None:
    patterns = ["po@example.com", "*.bot@example.com"]
    assert is_excluded("PO@Example.com", patterns)
    assert is_excluded("build.bot@example.com", patterns)
    assert not is_excluded("robot.dev@example.com", patterns)


def test_build_roster_merges_and_dedupes() -> None:
    team = AdoTeam("t1", "Squad", ("A",))
    members = [AdoIdentity("one@example.com", "One"), AdoIdentity("excluded@example.com", "Ex")]
    records = [record(1, email="one@example.com", activity="Development"),
               record(2, email="two@example.com", assigned_to_name="Two", wit="Test Case"),
               record(3, email=None)]
    roster, excluded = build_roster([(team, members)], records, ["excluded@example.com"], RoleInferenceConfig())
    assert excluded == 1
    assert [(m.email, m.source, m.role, m.active_item_count) for m in roster] == [
        ("one@example.com", "team+assignee", "Dev", 1),
        ("two@example.com", "assignee", "QA", 1),
    ]


# =========================================================================== sync service


def _roster(db_path: Path, snapshot: str = SNAPSHOT) -> dict[str, dict]:
    with db.session(db_path) as conn:
        return {m["email"]: m for m in db.list_roster(conn, snapshot)}


def _items(db_path: Path, snapshot: str = SNAPSHOT) -> dict[int, dict]:
    with db.session(db_path) as conn:
        return {i["work_item_id"]: i for i in db.list_work_items(conn, snapshot)}


def test_full_sync_discovers_roster_and_persists_snapshot(fake_ado: FakeAdo, app_config, secrets, db_path) -> None:
    summary = run_ado_sync(app_config, secrets, db_path, now=NOW)

    assert summary.status == "success" and summary.snapshot_date == SNAPSHOT
    assert summary.teams == ["Checkout Squad", "Checkout Mobile"]
    assert (summary.roster_count, summary.work_item_count) == (4, 7)
    assert (summary.missing_target_date_count, summary.unassigned_count, summary.excluded_count) == (3, 1, 1)
    assert summary.warnings == []

    roster = _roster(db_path)
    assert set(roster) == {"dev.alpha@example.com", "qa.bravo@example.com", "mobile.charlie@example.com",
                           "contractor.delta@example.com"}
    alpha = roster["dev.alpha@example.com"]
    assert (alpha["role"], alpha["source"], alpha["teams"], alpha["active_item_count"]) == (
        "Dev", "team+assignee", ["Checkout Mobile", "Checkout Squad"], 1)
    assert roster["qa.bravo@example.com"]["role"] == "QA"
    assert roster["qa.bravo@example.com"]["active_item_count"] == 2
    assert roster["mobile.charlie@example.com"]["role"] == "Member"  # only a Bug: no signal
    delta = roster["contractor.delta@example.com"]
    assert (delta["source"], delta["role"], delta["teams"]) == ("assignee", "Dev", [])
    assert "build.bot@example.com" not in roster  # excluded via glob

    items = _items(db_path)
    assert items[101]["target_date"] == "2026-12-10"
    assert items[101]["target_date_field"] == "Microsoft.VSTS.Scheduling.TargetDate"
    assert (items[102]["target_date"], items[102]["target_date_field"]) == (
        "2026-12-12", "Microsoft.VSTS.Scheduling.DueDate")
    assert items[104]["target_date_field"] == "Microsoft.VSTS.Scheduling.FinishDate"
    assert {i for i, row in items.items() if row["target_date"] is None} == {103, 106, 107}
    assert items[101]["remaining_work"] == 6.0 and items[101]["activity"] == "Development"
    assert items[101]["changed_date"] == "2026-12-04T10:15:30.123000+00:00"
    assert items[106]["assigned_to_email"] is None

    with db.session(db_path) as conn:
        run = db.recent_runs(conn, "ado_sync", 1)[0]
        teams = db.list_teams(conn, SNAPSHOT)
    assert run["status"] == "success" and run["summary"]["roster_count"] == 4
    assert {t["team_name"]: t["matched_values"] for t in teams}["Checkout Mobile"] == [
        "Payments Platform\\Checkout\\Mobile"]


def test_sync_is_idempotent_within_a_day(fake_ado: FakeAdo, app_config, secrets, db_path) -> None:
    run_ado_sync(app_config, secrets, db_path, now=NOW)
    first_roster, first_items = _roster(db_path), _items(db_path)
    run_ado_sync(app_config, secrets, db_path, now=NOW + timedelta(hours=3))
    assert _roster(db_path) == first_roster
    assert {k: {c: v for c, v in row.items()} for k, row in _items(db_path).items()} == first_items

    fake_ado.wiql_ids = [101, 102, 103, 104, 105, 107]  # item 106 closed between runs
    run_ado_sync(app_config, secrets, db_path, now=NOW + timedelta(hours=5))
    assert 106 not in _items(db_path)
    with db.session(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM work_item_snapshots").fetchone()[0] == 6
        assert db.list_snapshot_dates(conn) == [SNAPSHOT]


def test_next_day_creates_a_new_snapshot(fake_ado: FakeAdo, app_config, secrets, db_path) -> None:
    run_ado_sync(app_config, secrets, db_path, now=NOW)
    fake_ado.wiql_ids = [101, 102]
    run_ado_sync(app_config, secrets, db_path, now=NOW + timedelta(days=1))
    with db.session(db_path) as conn:
        assert db.list_snapshot_dates(conn) == [SNAPSHOT, "2026-12-08"]
        assert db.latest_snapshot_date(conn) == "2026-12-08"
    assert len(_items(db_path, SNAPSHOT)) == 7  # history preserved
    assert set(_items(db_path, "2026-12-08")) == {101, 102}


def test_snapshot_date_uses_lead_timezone(fake_ado: FakeAdo, app_config, secrets, db_path) -> None:
    late_utc = datetime(2026, 12, 7, 20, 0, tzinfo=UTC)  # already Dec 8 in IST
    assert run_ado_sync(app_config, secrets, db_path, now=late_utc).snapshot_date == "2026-12-08"


def test_failed_sync_is_audited_and_keeps_previous_snapshot(fake_ado: FakeAdo, app_config, secrets, db_path) -> None:
    run_ado_sync(app_config, secrets, db_path, now=NOW)
    fake_ado.teams_route.mock(side_effect=None, return_value=httpx.Response(401))
    with pytest.raises(AdoAuthError):
        run_ado_sync(app_config, secrets, db_path, now=NOW + timedelta(days=1))
    with db.session(db_path) as conn:
        run = db.recent_runs(conn, "ado_sync", 1)[0]
        assert run["status"] == "failed" and "AdoAuthError" in run["error"]
        assert TEST_PAT not in run["error"]
        assert db.latest_snapshot_date(conn) == SNAPSHOT  # failed day never becomes "latest"
        assert conn.execute(
            "SELECT COUNT(*) FROM work_item_snapshots WHERE snapshot_date = '2026-12-08'").fetchone()[0] == 0


def test_missing_pat_fails_cleanly(app_config, db_path) -> None:
    with pytest.raises(AdoConfigurationError):
        run_ado_sync(app_config, Secrets(_env_file=None), db_path, now=NOW)
    with db.session(db_path) as conn:
        assert db.recent_runs(conn, "ado_sync", 1)[0]["status"] == "failed"


def test_no_matching_teams_falls_back_to_assignees(fake_ado: FakeAdo, app_config, secrets, db_path) -> None:
    fake_ado.teams = [t for t in fake_ado.teams if t["id"] in ("team-ledger", "team-root")]
    summary = run_ado_sync(app_config, secrets, db_path, now=NOW)
    assert summary.teams == [] and summary.roster_count == 4
    assert any("assignees only" in w for w in summary.warnings)
    assert {m["source"] for m in _roster(db_path).values()} == {"assignee"}


def test_all_ado_traffic_is_read_only_and_authenticated(fake_ado: FakeAdo, app_config, secrets, db_path) -> None:
    run_ado_sync(app_config, secrets, db_path, now=NOW)
    calls = list(fake_ado.router.calls)
    assert calls
    expected_auth = "Basic " + base64.b64encode(f":{TEST_PAT}".encode()).decode()
    for call in calls:
        req = call.request
        path = req.url.path.lower()
        assert req.method == "GET" or path.endswith(("/_apis/wit/wiql", "/_apis/wit/workitemsbatch")), path
        assert "capacit" not in path
        assert req.headers["Authorization"] == expected_auth
        assert req.url.params["api-version"] == "7.1"


# =========================================================================== API, dashboard, CLI


def test_api_sync_and_dashboard(fake_ado: FakeAdo, app_config, secrets, db_path) -> None:
    with TestClient(create_app(config=app_config, secrets=secrets, db_path=str(db_path))) as client:
        res = client.post("/api/sync/ado")
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["roster_count"] == 4 and body["missing_target_date_count"] == 3

        roster = client.get("/api/roster/latest").json()
        assert len(roster["members"]) == 4 and len(roster["teams"]) == 2
        items = client.get("/api/work-items/latest").json()
        assert items["count"] == 7 and items["missing_target_date_count"] == 3
        assert client.get("/api/sync/runs").json()["runs"][0]["status"] == "success"

        page = client.get("/").text
    assert page.count("MISSING") == 3
    assert 'class="missing"' in page
    for text in ("Alex Alpha", "Dana Delta", "Checkout Squad", "Checkout Mobile", "mistral-nemo", "Local"):
        assert text in page
    # Excluded identities never join the roster or the workload chart (their items stay in the board audit).
    team_panel = page.split('id="panel-team"')[1].split("</section>")[0]
    workload = page.split('class="meters"')[1].split("</ul>")[0]
    assert "Alex Alpha" in team_panel and "Alex Alpha" in workload
    assert "build.bot@example.com" not in team_panel and "Build Bot" not in workload
    assert "Build Bot" in page.split('id="items-table"')[1]
    assert f"{ADO_PROJECT_URL}/_workitems/edit/101" in page
    assert TEST_PAT not in page


def test_api_sync_error_mapping(fake_ado: FakeAdo, app_config, db_path) -> None:
    no_pat = create_app(config=app_config, secrets=Secrets(_env_file=None), db_path=str(db_path))
    with TestClient(no_pat) as client:
        res = client.post("/api/sync/ado")
        assert res.status_code == 503 and "ADO_PAT" in res.json()["detail"]

    fake_ado.teams_route.mock(side_effect=None, return_value=httpx.Response(401))
    secrets = Secrets(_env_file=None, ado_pat=TEST_PAT)
    with TestClient(create_app(config=app_config, secrets=secrets, db_path=str(db_path))) as client:
        res = client.post("/api/sync/ado")
        assert res.status_code == 502 and "rejected the PAT" in res.json()["detail"]
        page = client.get("/").text
    assert "Last ADO sync failed" in page


def test_cli_check_config_and_sync(fake_ado: FakeAdo, config_dict, tmp_path: Path,
                                   monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    import yaml

    cfg_path = tmp_path / "lead-config.yaml"
    cfg_path.write_text(yaml.safe_dump(config_dict), encoding="utf-8")
    db_file = tmp_path / "cli.db"

    assert cli.main(["--config", str(cfg_path), "check-config"]) == 0
    assert "ollama/mistral-nemo (local" in capsys.readouterr().out

    assert cli.main(["--config", str(cfg_path), "--db", str(db_file), "sync-ado"]) == 2  # no PAT
    assert "ADO_PAT" in capsys.readouterr().err

    monkeypatch.setenv("ADO_PAT", TEST_PAT)
    assert cli.main(["--config", str(cfg_path), "--db", str(db_file), "sync-ado"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["roster_count"] == 4 and out["status"] == "success"

    bad = tmp_path / "bad.yaml"
    bad.write_text(yaml.safe_dump({**config_dict, "llm": {"provider": "gemini", "model": "m"}}), encoding="utf-8")
    assert cli.main(["--config", str(bad), "check-config"]) == 1
    assert "allow_external_api" in capsys.readouterr().err
