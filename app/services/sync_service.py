"""Phase 1: ADO Area Path discovery and daily baseline snapshot capture.

Roster = members of ADO teams mapped to ``ado.area_path`` + assignees of active work items
under that path − ``ado.exclude_emails``. Nothing is hardcoded; no Sprint Capacity APIs.
Snapshots are keyed by ``snapshot_date`` (lead time zone) and replaced atomically, so
re-running a sync on the same day is idempotent.
"""

from __future__ import annotations

import fnmatch
import logging
import re
import threading
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from app import db
from app.clients.ado_client import BASE_FIELDS, AdoClient, AdoIdentity, AdoTeam
from app.config import AppConfig, RoleInferenceConfig, Secrets

logger = logging.getLogger(__name__)

RUN_TYPE = "ado_sync"
ROLE_DEV, ROLE_QA, ROLE_MEMBER = "Dev", "QA", "Member"

F_ACTIVITY = "Microsoft.VSTS.Common.Activity"
_IDENTITY_STR_RE = re.compile(r"^\s*(?P<name>.*?)\s*<(?P<email>[^<>]+)>\s*$")

_sync_lock = threading.Lock()


class SyncAlreadyRunning(Exception):
    """Another ADO sync is in progress in this process."""


@dataclass(frozen=True)
class WorkItemRecord:
    work_item_id: int
    title: str
    work_item_type: str
    state: str
    assigned_to_email: str | None
    assigned_to_name: str | None
    area_path: str | None
    iteration_path: str | None
    activity: str | None
    remaining_work: float | None
    original_estimate: float | None
    completed_work: float | None
    story_points: float | None
    priority: int | None
    target_date: str | None
    target_date_field: str | None
    changed_date: str | None
    created_date: str | None


@dataclass(frozen=True)
class RosterMember:
    email: str
    display_name: str
    role: str
    source: str  # 'team' | 'assignee' | 'team+assignee'
    teams: tuple[str, ...]
    active_item_count: int


@dataclass
class SyncSummary:
    run_id: int
    snapshot_date: str
    status: str
    area_path: str
    teams: list[str]
    roster_count: int
    work_item_count: int
    unassigned_count: int
    missing_target_date_count: int
    excluded_count: int
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# --------------------------------------------------------------------------- parsing helpers


def parse_identity(value: Any) -> tuple[str | None, str | None]:
    """Return ``(email, display_name)`` from an ADO IdentityRef dict or ``"Name <email>"`` string."""
    if not value:
        return None, None
    if isinstance(value, Mapping):
        email = str(value.get("uniqueName") or "").strip().lower()
        name = str(value.get("displayName") or "").strip()
        return (email if "@" in email else None), (name or email or None)
    text = str(value).strip()
    match = _IDENTITY_STR_RE.match(text)
    if match:
        email = match.group("email").strip().lower()
        return (email if "@" in email else None), (match.group("name") or email)
    if "@" in text:
        return text.lower(), text
    return None, text or None


def _parse_datetime(raw: Any) -> datetime | None:
    if raw in (None, ""):
        return None
    if isinstance(raw, datetime):
        dt = raw
    else:
        try:
            dt = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def to_local_date(raw: Any, tz: ZoneInfo) -> date | None:
    """ADO stores date pickers as UTC instants of the user's local midnight: convert, then take the date."""
    dt = _parse_datetime(raw)
    return dt.astimezone(tz).date() if dt else None


def to_utc_iso(raw: Any) -> str | None:
    dt = _parse_datetime(raw)
    if dt is None:
        return None if raw in (None, "") else str(raw)
    return dt.astimezone(UTC).isoformat()


def _to_float(raw: Any) -> float | None:
    if raw in (None, ""):
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _to_int(raw: Any) -> int | None:
    value = _to_float(raw)
    return int(value) if value is not None else None


def resolve_target_date(
    fields: Mapping[str, Any], ordered_fields: Sequence[str], tz: ZoneInfo
) -> tuple[str | None, str | None]:
    """First non-empty, parseable field in ``ordered_fields`` wins → ``(iso_date, field_ref)``."""
    for ref in ordered_fields:
        local = to_local_date(fields.get(ref), tz)
        if local is not None:
            return local.isoformat(), ref
    return None, None


def to_record(item: Mapping[str, Any], target_date_fields: Sequence[str], tz: ZoneInfo) -> WorkItemRecord:
    f: Mapping[str, Any] = item.get("fields") or {}
    email, name = parse_identity(f.get("System.AssignedTo"))
    target_date, target_field = resolve_target_date(f, target_date_fields, tz)
    return WorkItemRecord(
        work_item_id=int(item.get("id") or f.get("System.Id")),
        title=str(f.get("System.Title") or ""),
        work_item_type=str(f.get("System.WorkItemType") or ""),
        state=str(f.get("System.State") or ""),
        assigned_to_email=email,
        assigned_to_name=name,
        area_path=f.get("System.AreaPath"),
        iteration_path=f.get("System.IterationPath"),
        activity=(str(f.get(F_ACTIVITY)).strip() or None) if f.get(F_ACTIVITY) else None,
        remaining_work=_to_float(f.get("Microsoft.VSTS.Scheduling.RemainingWork")),
        original_estimate=_to_float(f.get("Microsoft.VSTS.Scheduling.OriginalEstimate")),
        completed_work=_to_float(f.get("Microsoft.VSTS.Scheduling.CompletedWork")),
        story_points=_to_float(f.get("Microsoft.VSTS.Scheduling.StoryPoints")),
        priority=_to_int(f.get("Microsoft.VSTS.Common.Priority")),
        target_date=target_date,
        target_date_field=target_field,
        changed_date=to_utc_iso(f.get("System.ChangedDate")),
        created_date=to_utc_iso(f.get("System.CreatedDate")),
    )


# --------------------------------------------------------------------------- roster logic


def _role_vote(record: WorkItemRecord, rules: RoleInferenceConfig) -> str | None:
    def norm(values: Sequence[str]) -> set[str]:
        return {v.strip().lower() for v in values}

    activity = (record.activity or "").strip().lower()
    if activity:
        if activity in norm(rules.qa_activities):
            return ROLE_QA
        if activity in norm(rules.dev_activities):
            return ROLE_DEV
    wit = record.work_item_type.strip().lower()
    if wit in norm(rules.qa_work_item_types):
        return ROLE_QA
    if wit in norm(rules.dev_work_item_types):
        return ROLE_DEV
    return None


def infer_role(items: Sequence[WorkItemRecord], rules: RoleInferenceConfig) -> str:
    """Majority vote: Activity first, Work Item Type as fallback; tie or no signal → Member."""
    votes = [v for v in (_role_vote(i, rules) for i in items) if v]
    dev, qa = votes.count(ROLE_DEV), votes.count(ROLE_QA)
    if dev > qa:
        return ROLE_DEV
    if qa > dev:
        return ROLE_QA
    return ROLE_MEMBER


def is_excluded(email: str, patterns: Sequence[str]) -> bool:
    """Case-insensitive exact or glob match (e.g. ``*-bot@example.com``)."""
    email = email.lower()
    return any(fnmatch.fnmatchcase(email, p.lower()) for p in patterns)


def build_roster(
    team_members: Sequence[tuple[AdoTeam, Sequence[AdoIdentity]]],
    records: Sequence[WorkItemRecord],
    exclude_patterns: Sequence[str],
    rules: RoleInferenceConfig,
) -> tuple[list[RosterMember], int]:
    """Merge team membership with active assignees; returns ``(roster, excluded_count)``."""
    people: dict[str, dict[str, Any]] = {}
    for team, members in team_members:
        for member in members:
            entry = people.setdefault(
                member.email, {"name": member.display_name, "teams": set(), "in_team": False, "assignee": False}
            )
            entry["in_team"] = True
            entry["teams"].add(team.name)

    items_by_email: dict[str, list[WorkItemRecord]] = defaultdict(list)
    for record in records:
        if not record.assigned_to_email:
            continue
        items_by_email[record.assigned_to_email].append(record)
        entry = people.setdefault(
            record.assigned_to_email,
            {"name": record.assigned_to_name or record.assigned_to_email, "teams": set(), "in_team": False,
             "assignee": False},
        )
        entry["assignee"] = True

    roster: list[RosterMember] = []
    excluded = 0
    for email, entry in people.items():
        if is_excluded(email, exclude_patterns):
            excluded += 1
            continue
        items = items_by_email.get(email, [])
        if entry["in_team"] and entry["assignee"]:
            source = "team+assignee"
        elif entry["in_team"]:
            source = "team"
        else:
            source = "assignee"
        roster.append(
            RosterMember(
                email=email,
                display_name=entry["name"],
                role=infer_role(items, rules),
                source=source,
                teams=tuple(sorted(entry["teams"], key=str.lower)),
                active_item_count=len(items),
            )
        )
    roster.sort(key=lambda m: (m.display_name.lower(), m.email))
    return roster, excluded


# --------------------------------------------------------------------------- orchestration


def _make_client(cfg: AppConfig, secrets: Secrets) -> AdoClient:
    pat = secrets.ado_pat.get_secret_value() if secrets.ado_pat else None
    return AdoClient(
        cfg.ado.organization,
        cfg.ado.project,
        pat,
        base_url=cfg.ado.base_url,
        api_version=cfg.ado.api_version,
    )


def run_ado_sync(
    cfg: AppConfig,
    secrets: Secrets,
    db_path: str | Path,
    *,
    client: AdoClient | None = None,
    now: datetime | None = None,
) -> SyncSummary:
    """Discover roster + active items and persist today's snapshot. Thread-safe (one at a time)."""
    if not _sync_lock.acquire(blocking=False):
        raise SyncAlreadyRunning("An ADO sync is already running; try again shortly.")
    try:
        return _run_ado_sync(cfg, secrets, db_path, client=client, now=now)
    finally:
        _sync_lock.release()


def _run_ado_sync(
    cfg: AppConfig,
    secrets: Secrets,
    db_path: str | Path,
    *,
    client: AdoClient | None,
    now: datetime | None,
) -> SyncSummary:
    tz = cfg.tz
    snapshot_date = (now or datetime.now(UTC)).astimezone(tz).date().isoformat()
    ado = cfg.ado

    with db.session(db_path) as conn:
        run_id = db.start_run(conn, RUN_TYPE, snapshot_date, db.utc_now_iso())

    owns_client = client is None
    try:
        if client is None:
            client = _make_client(cfg, secrets)
        teams = client.discover_teams(ado.area_path, include_sub_areas=ado.include_sub_areas)
        team_members = [(team, client.list_team_members(team.id)) for team in teams]
        ids = client.query_active_ids(
            ado.area_path,
            include_sub_areas=ado.include_sub_areas,
            closed_states=ado.closed_states,
            work_item_types=ado.work_item_types,
        )
        raw_items = client.get_work_items(ids, [*BASE_FIELDS, *ado.target_date_fields]) if ids else []
        records = [to_record(item, ado.target_date_fields, tz) for item in raw_items]
        roster, excluded_count = build_roster(team_members, records, ado.exclude_emails, ado.role_inference)

        warnings: list[str] = []
        if not teams:
            warnings.append(
                f"No ADO team's area settings map to '{ado.area_path}'; roster was built from work item "
                "assignees only."
            )
        if not roster:
            warnings.append("No roster members discovered: check ado.area_path and ado.exclude_emails.")

        summary = SyncSummary(
            run_id=run_id,
            snapshot_date=snapshot_date,
            status="success",
            area_path=ado.area_path,
            teams=[t.name for t in teams],
            roster_count=len(roster),
            work_item_count=len(records),
            unassigned_count=sum(1 for r in records if not r.assigned_to_email),
            missing_target_date_count=sum(1 for r in records if r.target_date is None),
            excluded_count=excluded_count,
            warnings=warnings,
        )
        captured_at = db.utc_now_iso()
        with db.session(db_path) as conn, db.transaction(conn):
            db.replace_ado_snapshot(
                conn,
                snapshot_date,
                teams=[{"team_id": t.id, "team_name": t.name, "matched_values": t.matched_values} for t in teams],
                roster=[asdict(m) for m in roster],
                work_items=[asdict(r) for r in records],
                captured_at=captured_at,
            )
            db.finish_run(conn, run_id, status="success", finished_at=captured_at, summary=summary.to_dict())
        for warning in warnings:
            logger.warning(warning)
        logger.info(
            "ADO sync %s: %d team(s), %d member(s), %d active item(s), %d missing target date(s)",
            snapshot_date, len(teams), len(roster), len(records), summary.missing_target_date_count,
        )
        return summary
    except Exception as exc:
        with db.session(db_path) as conn:
            db.finish_run(
                conn, run_id, status="failed", finished_at=db.utc_now_iso(), error=f"{type(exc).__name__}: {exc}"
            )
        logger.error("ADO sync failed: %s", exc)
        raise
    finally:
        if owns_client and client is not None:
            client.close()
