"""Read-only Azure DevOps REST client for Area Path team/roster discovery and work items.

Required PAT scopes: ``Work Items (Read)`` and ``Project and Team (Read)``, nothing else.
The client refuses to issue any write call (``_assert_read_only``) and never touches the
Sprint Capacity APIs. All HTTP goes through an injectable ``httpx.Client`` (respx-mockable).
"""

from __future__ import annotations

import logging
import ssl
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from app.clients._http import request_with_retry
from app.clients.tls import default_ssl_context, is_tls_verification_error, tls_failure_hint

logger = logging.getLogger(__name__)

# Fields always requested from workitemsbatch (target-date fields are appended from config).
BASE_FIELDS: tuple[str, ...] = (
    "System.Id",
    "System.Title",
    "System.WorkItemType",
    "System.State",
    "System.AssignedTo",
    "System.AreaPath",
    "System.IterationPath",
    "System.ChangedDate",
    "System.CreatedDate",
    "Microsoft.VSTS.Common.Activity",
    "Microsoft.VSTS.Common.Priority",
    "Microsoft.VSTS.Scheduling.RemainingWork",
    "Microsoft.VSTS.Scheduling.OriginalEstimate",
    "Microsoft.VSTS.Scheduling.CompletedWork",
    "Microsoft.VSTS.Scheduling.StoryPoints",
)

# The only POST endpoints allowed: both are read-only queries.
_READ_ONLY_POST_SUFFIXES: tuple[str, ...] = ("/_apis/wit/wiql", "/_apis/wit/workitemsbatch")
_FORBIDDEN_PATH_FRAGMENTS: tuple[str, ...] = ("capacit",)  # capacity, capacities


class AdoError(Exception):
    """Base error for Azure DevOps calls. Messages never contain the PAT."""


class AdoConfigurationError(AdoError):
    """Local misconfiguration, e.g. ``ADO_PAT`` not set."""


class AdoAuthError(AdoError):
    """The PAT was rejected (401/403, or ADO's 203 HTML sign-in page)."""


class AdoApiError(AdoError):
    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class AdoTLSError(AdoApiError):
    """The TLS certificate chain could not be verified (typically corporate HTTPS inspection)."""


class AdoReadOnlyViolation(AdoError):
    """Raised if code attempts a non-read-only ADO call (guardrail)."""


@dataclass(frozen=True)
class AdoTeam:
    id: str
    name: str
    matched_values: tuple[str, ...]


@dataclass(frozen=True)
class AdoIdentity:
    email: str
    display_name: str
    id: str | None = None


def wiql_literal(value: str) -> str:
    """Quote a WIQL string literal (single quotes are escaped by doubling)."""
    return "'" + value.replace("'", "''") + "'"


def build_active_items_wiql(
    area_path: str,
    *,
    include_sub_areas: bool,
    closed_states: Sequence[str],
    work_item_types: Sequence[str] = (),
) -> str:
    clauses = [
        "[System.TeamProject] = @project",
        f"[System.AreaPath] {'UNDER' if include_sub_areas else '='} {wiql_literal(area_path)}",
    ]
    if closed_states:
        clauses.append(f"[System.State] NOT IN ({', '.join(wiql_literal(s) for s in closed_states)})")
    if work_item_types:
        clauses.append(f"[System.WorkItemType] IN ({', '.join(wiql_literal(t) for t in work_item_types)})")
    return "SELECT [System.Id] FROM WorkItems WHERE " + " AND ".join(clauses) + " ORDER BY [System.Id]"


def area_value_matches(value: str, area_path: str, *, include_sub_areas: bool) -> bool:
    """True if a team field value maps to ``area_path`` (exact, or a descendant when enabled)."""
    v = value.strip().strip("\\").lower()
    a = area_path.strip().strip("\\").lower()
    if v == a:
        return True
    return include_sub_areas and v.startswith(a + "\\")


def _chunks(items: Sequence[int], size: int) -> Iterator[list[int]]:
    for start in range(0, len(items), size):
        yield list(items[start : start + size])


class AdoClient:
    BATCH_SIZE = 200  # workitemsbatch hard limit
    WIQL_MAX_RESULTS = 20000  # WIQL result cap

    def __init__(
        self,
        organization: str,
        project: str,
        pat: str | None,
        *,
        base_url: str = "https://dev.azure.com",
        api_version: str = "7.1",
        http_client: httpx.Client | None = None,
        ssl_context: ssl.SSLContext | None = None,
        timeout: float = 30.0,
        page_size: int = 100,
        max_attempts: int = 3,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not pat:
            raise AdoConfigurationError(
                "ADO_PAT is not set. Add a read-only PAT (Work Items: Read, Project and Team: Read) to .env."
            )
        self._owns_client = http_client is None
        self._http = http_client or httpx.Client(timeout=timeout, verify=ssl_context or default_ssl_context())
        self._auth = httpx.BasicAuth("", pat)
        self._api_version = api_version
        self._page_size = page_size
        self._max_attempts = max_attempts
        self._sleep = sleep
        self.org_url = f"{base_url.rstrip('/')}/{quote(organization, safe='')}"
        self._project = quote(project, safe="")
        self.project_url = f"{self.org_url}/{self._project}"

    # ------------------------------------------------------------------ lifecycle

    def close(self) -> None:
        if self._owns_client:
            self._http.close()

    def __enter__(self) -> AdoClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------ transport

    @staticmethod
    def _assert_read_only(method: str, url: str) -> None:
        path = urlsplit(url).path.lower()
        if any(fragment in path for fragment in _FORBIDDEN_PATH_FRAGMENTS):
            raise AdoReadOnlyViolation(f"Refusing ADO call to a forbidden endpoint: {path}")
        if method == "GET":
            return
        if method == "POST" and path.endswith(_READ_ONLY_POST_SUFFIXES):
            return
        raise AdoReadOnlyViolation(f"Refusing non-read-only ADO call: {method} {path}")

    def _send(self, method: str, url: str, *, params: dict[str, Any] | None = None, **kwargs: Any) -> httpx.Response:
        method = method.upper()
        self._assert_read_only(method, url)
        query = {"api-version": self._api_version, **(params or {})}
        try:
            return request_with_retry(
                self._http,
                method,
                url,
                params=query,
                auth=self._auth,
                headers={"Accept": "application/json"},
                max_attempts=self._max_attempts,
                sleep=self._sleep,
                **kwargs,
            )
        except httpx.HTTPError as exc:
            if is_tls_verification_error(exc):
                raise AdoTLSError(tls_failure_hint(urlsplit(url).hostname or url, exc)) from exc
            raise AdoApiError(f"Could not reach Azure DevOps ({type(exc).__name__}): {exc}") from exc

    @staticmethod
    def _error_message(response: httpx.Response) -> str:
        try:
            payload = response.json()
            if isinstance(payload, dict) and payload.get("message"):
                return str(payload["message"])[:500]
        except ValueError:
            pass
        return response.text[:300]

    def _json_or_raise(self, response: httpx.Response) -> dict[str, Any]:
        status = response.status_code
        content_type = response.headers.get("content-type", "")
        if status in (401, 403) or (status == 203 and "html" in content_type):
            raise AdoAuthError(
                f"Azure DevOps rejected the PAT (HTTP {status}). Verify ADO_PAT is valid and has the "
                "'Work Items (Read)' and 'Project and Team (Read)' scopes."
            )
        if status >= 400:
            raise AdoApiError(
                f"Azure DevOps {response.request.method} {urlsplit(str(response.request.url)).path} "
                f"failed with HTTP {status}: {self._error_message(response)}",
                status_code=status,
            )
        if "json" not in content_type:
            raise AdoAuthError(
                "Azure DevOps returned a non-JSON response (usually a sign-in page): check ADO_PAT."
            )
        data = response.json()
        if not isinstance(data, dict):
            raise AdoApiError("Unexpected Azure DevOps response shape (expected a JSON object)")
        return data

    def _get_json(self, url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._json_or_raise(self._send("GET", url, params=params))

    def _paged(self, url: str) -> Iterator[dict[str, Any]]:
        skip = 0
        while True:
            data = self._get_json(url, params={"$top": self._page_size, "$skip": skip})
            page = data.get("value") or []
            yield from page
            if len(page) < self._page_size:
                return
            skip += len(page)

    # ------------------------------------------------------------------ teams & members

    def list_teams(self) -> list[dict[str, Any]]:
        return list(self._paged(f"{self.org_url}/_apis/projects/{self._project}/teams"))

    def get_team_field_values(self, team_id: str) -> list[str]:
        url = f"{self.project_url}/{quote(team_id, safe='')}/_apis/work/teamsettings/teamfieldvalues"
        data = self._get_json(url)
        return [str(v.get("value", "")) for v in data.get("values") or [] if v.get("value")]

    def discover_teams(self, area_path: str, *, include_sub_areas: bool) -> list[AdoTeam]:
        """Teams whose team-field (area) values map to ``area_path``."""
        matched: list[AdoTeam] = []
        for team in self.list_teams():
            team_id, name = str(team.get("id", "")), str(team.get("name", ""))
            if not team_id:
                continue
            values = self.get_team_field_values(team_id)
            hits = tuple(v for v in values if area_value_matches(v, area_path, include_sub_areas=include_sub_areas))
            if hits:
                matched.append(AdoTeam(id=team_id, name=name or team_id, matched_values=hits))
        logger.info("Discovered %d ADO team(s) mapped to area path %r", len(matched), area_path)
        return matched

    def list_team_members(self, team_id: str) -> list[AdoIdentity]:
        url = f"{self.org_url}/_apis/projects/{self._project}/teams/{quote(team_id, safe='')}/members"
        members: list[AdoIdentity] = []
        for entry in self._paged(url):
            identity = entry.get("identity") if isinstance(entry.get("identity"), dict) else entry
            if identity.get("isContainer"):
                continue  # ADO groups nested in a team are not people
            email = str(identity.get("uniqueName") or "").strip().lower()
            if "@" not in email:
                continue  # service/group identities without an email
            members.append(
                AdoIdentity(email=email, display_name=str(identity.get("displayName") or email), id=identity.get("id"))
            )
        return members

    # ------------------------------------------------------------------ work items

    def query_active_ids(
        self,
        area_path: str,
        *,
        include_sub_areas: bool,
        closed_states: Sequence[str],
        work_item_types: Sequence[str] = (),
    ) -> list[int]:
        query = build_active_items_wiql(
            area_path,
            include_sub_areas=include_sub_areas,
            closed_states=closed_states,
            work_item_types=work_item_types,
        )
        response = self._send(
            "POST", f"{self.project_url}/_apis/wit/wiql", params={"$top": self.WIQL_MAX_RESULTS}, json={"query": query}
        )
        data = self._json_or_raise(response)
        ids = [int(w["id"]) for w in data.get("workItems") or [] if "id" in w]
        if len(ids) >= self.WIQL_MAX_RESULTS:
            logger.warning("WIQL returned the maximum %d items; results may be truncated", self.WIQL_MAX_RESULTS)
        return ids

    @staticmethod
    def _is_unknown_field_error(response: httpx.Response) -> bool:
        text = response.text.lower()
        return response.status_code == 400 and ("tf51535" in text or "cannot find field" in text)

    def get_work_items(self, ids: Sequence[int], fields: Iterable[str] | None = None) -> list[dict[str, Any]]:
        """Fetch work items in chunks of 200 via ``workitemsbatch``.

        If ADO rejects a requested field (e.g. a custom target-date field that does not exist in
        this process), retry without ``fields`` so all fields are returned.
        """
        url = f"{self.project_url}/_apis/wit/workitemsbatch"
        requested = list(dict.fromkeys(fields)) if fields else None
        results: list[dict[str, Any]] = []
        for chunk in _chunks(list(ids), self.BATCH_SIZE):
            body: dict[str, Any] = {"ids": chunk, "errorPolicy": "omit"}
            if requested:
                body["fields"] = requested
            response = self._send("POST", url, json=body)
            if requested and self._is_unknown_field_error(response):
                logger.warning(
                    "ADO rejected a requested field (%s); falling back to fetching all fields",
                    self._error_message(response),
                )
                requested = None
                body.pop("fields")
                response = self._send("POST", url, json=body)
            data = self._json_or_raise(response)
            results.extend(item for item in data.get("value") or [] if item)
        return results
