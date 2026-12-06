"""Shared fixtures. Every external API is mocked with respx; real sockets are blocked."""

from __future__ import annotations

import copy
import json
import socket
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from app import db
from app.config import AppConfig, Secrets, parse_config

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).parent / "fixtures"

ADO_ORG_URL = "https://dev.azure.com/contoso-test"
ADO_PROJECT_URL = f"{ADO_ORG_URL}/Payments%20Platform"
TEST_PAT = "test-pat-SENTINEL-5f3c"

SECRET_ENV_VARS = (
    "ADO_PAT", "CIRCLEBACK_API_KEY", "CIRCLEBACK_WEBHOOK_SECRET", "LLM_API_KEY", "OPENAI_API_KEY",
    "AZURE_OPENAI_API_KEY", "GEMINI_API_KEY", "ANTHROPIC_API_KEY", "OLLAMA_BASE_URL", "GRAPH_TENANT_ID",
    "GRAPH_CLIENT_ID", "GRAPH_CLIENT_SECRET", "GRAPH_ACCESS_TOKEN", "CONFIG_PATH", "DB_PATH", "EXTRA_CA_CERTS",
)


@pytest.fixture(autouse=True)
def _isolate_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No real secrets, no repo ``.env``, and no real network for any test."""
    for name in SECRET_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)  # pydantic-settings reads ``.env`` from the CWD

    def _blocked(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("Real network access attempted during tests: mock it with respx")

    monkeypatch.setattr(socket.socket, "connect", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)


def load_fixture(*parts: str) -> Any:
    return json.loads((FIXTURES.joinpath(*parts)).read_text(encoding="utf-8"))


@pytest.fixture
def config_dict() -> dict[str, Any]:
    return {
        "lead": {"display_name": "Test Lead", "email": "lead@example.com", "timezone": "Asia/Kolkata"},
        "ado": {
            "organization": "contoso-test",
            "project": "Payments Platform",
            "area_path": "Payments Platform\\Checkout",
            "include_sub_areas": True,
            "exclude_emails": ["*.bot@example.com"],
        },
    }


@pytest.fixture
def app_config(config_dict: dict[str, Any]) -> AppConfig:
    return parse_config(config_dict)


@pytest.fixture
def secrets() -> Secrets:
    return Secrets(_env_file=None, ado_pat=TEST_PAT)


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "data" / "pulse_history.db"
    db.init_db(path)
    return path


class FakeAdo:
    """Stateful respx-backed fake of the read-only ADO endpoints used in Phase 1."""

    def __init__(self, router: respx.MockRouter) -> None:
        self.router = router
        self.teams: list[dict[str, Any]] = load_fixture("ado", "teams.json")["value"]
        self.field_values: dict[str, Any] = load_fixture("ado", "team_field_values.json")
        self.members: dict[str, list[dict[str, Any]]] = load_fixture("ado", "team_members.json")
        self.items: dict[int, dict[str, Any]] = {
            item["id"]: item for item in load_fixture("ado", "workitems.json")["value"]
        }
        self.wiql_ids: list[int] | None = None  # None → all fixture items
        self.reject_fields_once = False
        self.batch_bodies: list[dict[str, Any]] = []
        self.wiql_bodies: list[dict[str, Any]] = []
        self.teams_route = router.get(f"{ADO_ORG_URL}/_apis/projects/Payments%20Platform/teams").mock(
            side_effect=self._paged(lambda: self.teams)
        )
        self.field_values_route = router.get(
            url__regex=rf"^{ADO_PROJECT_URL}/(?P<team>[^/]+)/_apis/work/teamsettings/teamfieldvalues"
        ).mock(side_effect=self._field_values)
        self.members_route = router.get(
            url__regex=rf"^{ADO_ORG_URL}/_apis/projects/Payments%20Platform/teams/(?P<team>[^/]+)/members"
        ).mock(side_effect=self._members)
        self.wiql_route = router.post(f"{ADO_PROJECT_URL}/_apis/wit/wiql").mock(side_effect=self._wiql)
        self.batch_route = router.post(f"{ADO_PROJECT_URL}/_apis/wit/workitemsbatch").mock(side_effect=self._batch)

    @staticmethod
    def _page(values: list[dict[str, Any]], request: httpx.Request) -> httpx.Response:
        skip = int(request.url.params.get("$skip", 0))
        top = int(request.url.params.get("$top", 100))
        page = values[skip : skip + top]
        return httpx.Response(200, json={"count": len(page), "value": page})

    def _paged(self, values: Callable[[], list[dict[str, Any]]]) -> Callable[[httpx.Request], httpx.Response]:
        return lambda request: self._page(values(), request)

    def _field_values(self, request: httpx.Request, team: str) -> httpx.Response:
        if team not in self.field_values:
            return httpx.Response(404, json={"message": f"team {team} not found"})
        return httpx.Response(200, json=self.field_values[team])

    def _members(self, request: httpx.Request, team: str) -> httpx.Response:
        return self._page(self.members.get(team, []), request)

    def _wiql(self, request: httpx.Request) -> httpx.Response:
        self.wiql_bodies.append(json.loads(request.content))
        ids = self.wiql_ids if self.wiql_ids is not None else sorted(self.items)
        return httpx.Response(200, json={"queryType": "flat", "workItems": [{"id": i} for i in ids]})

    def _batch(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.batch_bodies.append(body)
        if "fields" in body and self.reject_fields_once:
            self.reject_fields_once = False
            return httpx.Response(
                400, json={"message": "TF51535: Cannot find field Microsoft.VSTS.Scheduling.DueDate."}
            )
        values = []
        for wid in body["ids"]:
            item = self.items.get(wid) or {"id": wid, "fields": {"System.Id": wid, "System.Title": f"Item {wid}",
                                                                  "System.WorkItemType": "Task",
                                                                  "System.State": "Active"}}
            values.append(copy.deepcopy(item))
        return httpx.Response(200, json={"count": len(values), "value": values})


@pytest.fixture
def respx_router() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        yield router


@pytest.fixture
def fake_ado(respx_router: respx.MockRouter) -> FakeAdo:
    return FakeAdo(respx_router)
