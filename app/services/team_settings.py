"""Settings the lead changes on the Overview tab: which members are active, and the delivery stage of each ADO state.

Both are stored in SQLite (migration 9), never in the YAML (mounted read-only) and never in ADO.

* **Active members.** A member marked inactive (moved to another team, or left) is hidden wherever data is read:
  the drift engine leaves out their work items, their stored alerts are not listed (so no check-in reaches them),
  their standups are not shown, and they are not offered for weekly summaries. Nothing is deleted, so marking them
  active again brings everything back. The roster itself still comes only from ADO.
* **Stages.** Each ADO state seen on the board can be given a stage (Dev, QA automation, QA sign-off, Signed off).
  A stage picked here wins over ``ado.stage_states``; picking the YAML's own stage removes the dashboard entry.

After a change, the routes evaluate drift for the latest snapshot again, so stored alerts and the digest agree.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Mapping
from typing import Any

from app import db
from app.config import STAGE_NAMES, AppConfig
from app.services import milestones as ms
from app.services.sync_service import is_excluded

MAX_STATE_LENGTH = 100
SOURCE_LABELS = {ms.SOURCE_DASHBOARD: "Set here", ms.SOURCE_YAML: "YAML", ms.SOURCE_DEFAULT: "Not listed: Dev"}


class SettingsError(ValueError):
    """A change that names an unknown member, an unknown stage, or no state."""


# =========================================================================== members


def _board_counts(conn: sqlite3.Connection, snapshot: str | None) -> Counter[str]:
    if snapshot is None:
        return Counter()
    return Counter((i["assigned_to_email"] or "").lower() for i in db.list_work_items(conn, snapshot))


def members_view(conn: sqlite3.Connection, cfg: AppConfig) -> dict[str, Any]:
    """Everyone the lead can mark active or inactive: the current ADO roster first, then earlier members."""
    latest = db.latest_snapshot_date(conn)
    inactive = db.inactive_members(conn)
    counts = _board_counts(conn, latest)
    directory = db.member_directory(conn)
    rows: dict[str, dict[str, Any]] = {}
    for m in db.list_roster(conn, latest) if latest else []:
        email = m["email"].lower()
        rows[email] = {"email": email, "name": m["display_name"], "role": m["role"], "on_board": True,
                       "items": counts.get(email, 0), "last_seen": latest}
    for email, person in directory.items():
        if email not in rows and not is_excluded(email, cfg.ado.exclude_emails):
            rows[email] = {"email": email, "name": person["display_name"], "role": person["role"], "on_board": False,
                           "items": counts.get(email, 0), "last_seen": person["last_seen"]}
    for email in inactive:  # always listed, so it can be marked active again
        rows.setdefault(email, {"email": email, "name": email, "role": "Member", "on_board": False,
                                "items": counts.get(email, 0), "last_seen": None})
    for row in rows.values():
        row["active"] = row["email"] not in inactive
        row["inactive_since"] = inactive.get(row["email"], "")[:10] or None
    ordered = sorted(rows.values(), key=lambda r: (not r["on_board"], r["name"].casefold(), r["email"]))
    board = [r for r in ordered if r["on_board"]]
    return {
        "board": board,
        "earlier": [r for r in ordered if not r["on_board"]],
        "active": sum(1 for r in board if r["active"]),
        "inactive": sum(1 for r in ordered if not r["active"]),
        "hidden_items": sum(counts.get(email, 0) for email in inactive),
        "snapshot_date": latest,
    }


def save_members(conn: sqlite3.Connection, cfg: AppConfig, changes: Mapping[str, bool], *, now: str) -> dict[str, Any]:
    """Mark members active or inactive. Every email must be someone the dashboard lists; nothing else is stored."""
    view = members_view(conn, cfg)
    known = {r["email"] for r in [*view["board"], *view["earlier"]]}
    wanted = {email.strip().lower(): bool(active) for email, active in changes.items()}
    unknown = sorted(email for email in wanted if email not in known)
    if unknown:
        raise SettingsError(f"Not a team member on the dashboard: {', '.join(unknown[:5])}")
    before = db.inactive_members(conn)
    changed = {email: active for email, active in wanted.items() if active == (email in before)}
    with db.transaction(conn):
        db.set_members_active(conn, changed, now=now)
    return {
        "activated": sorted(email for email, active in changed.items() if active),
        "deactivated": sorted(email for email, active in changed.items() if not active),
        "inactive": len(db.inactive_members(conn)),
    }


# =========================================================================== stages


def stages_view(conn: sqlite3.Connection, cfg: AppConfig) -> dict[str, Any]:
    """Each ADO state on the board, or named by the YAML or the dashboard, with its stage and where that came from."""
    latest = db.latest_snapshot_date(conn)
    stage_map = ms.load_stage_map(conn, cfg)
    counts: Counter[str] = Counter()
    names: dict[str, str] = {}  # spelled as on the board, else as in the YAML or as picked here
    for item in db.list_work_items(conn, latest) if latest else []:
        key = ms.fold(item["state"])
        counts[key] += 1
        names.setdefault(key, item["state"].strip())
    for key, state in stage_map.names.items():
        names.setdefault(key, state)
    rows = []
    for key, state in names.items():
        stage, source = stage_map.stage(state), stage_map.source(state)
        rows.append({
            "state": state, "items": counts.get(key, 0), "on_board": key in counts,
            "stage": stage, "stage_label": ms.STAGE_LABELS[stage],
            "yaml_stage": stage_map.yaml_stage(state), "yaml_stage_label": ms.STAGE_LABELS[stage_map.yaml_stage(state)],
            "source": source, "source_label": SOURCE_LABELS[source],
        })
    rows.sort(key=lambda r: (not r["on_board"], ms.STAGE_ORDER[r["stage"]], -r["items"], r["state"].casefold()))
    by_stage: Counter[str] = Counter()
    for r in rows:
        by_stage[r["stage"]] += r["items"]
    return {
        "rows": rows,
        "stages": ms.STAGES,
        "by_stage": [{"stage": key, "label": label, "items": by_stage.get(key, 0)} for key, label in ms.STAGES],
        "all_dev": bool(counts) and all(r["stage"] == ms.STAGE_DEV for r in rows if r["on_board"]),
        "dashboard_count": sum(1 for r in rows if r["source"] == ms.SOURCE_DASHBOARD),
        "snapshot_date": latest,
    }


def save_stages(conn: sqlite3.Connection, cfg: AppConfig, stages: Mapping[str, str], *, now: str) -> dict[str, Any]:
    """Set the stage of each ADO state given. A state set to its YAML stage goes back to the YAML."""
    clean: dict[str, str] = {}
    for state, stage in stages.items():
        name = " ".join(str(state).split())
        if not name or len(name) > MAX_STATE_LENGTH:
            raise SettingsError(f"State names must be 1 to {MAX_STATE_LENGTH} characters long")
        if stage not in STAGE_NAMES:
            raise SettingsError(f"Unknown stage {stage!r} for {name!r}: use one of {', '.join(STAGE_NAMES)}")
        clean[name] = stage
    stage_map = ms.load_stage_map(conn, cfg)
    to_set = {state: stage for state, stage in clean.items()
              if stage != stage_map.yaml_stage(state) and stage != stage_map.dashboard.get(ms.fold(state))}
    to_clear = [state for state, stage in clean.items()
                if stage == stage_map.yaml_stage(state) and ms.fold(state) in stage_map.dashboard]
    with db.transaction(conn):
        db.save_state_stages(conn, set_stages=to_set, clear=to_clear, now=now)
    return {"set": sorted(to_set), "back_to_yaml": sorted(to_clear),
            "changed": bool(to_set or to_clear)}
