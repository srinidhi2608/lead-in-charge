"""SQLite schema, migrations and repository helpers for ``pulse_history.db``.

* One connection per unit of work (``session``), WAL journal, foreign keys on.
* Transactions are explicit (``isolation_level=None`` + ``transaction()``), so snapshot
  replacement is atomic.
* Migrations are an ordered tuple of statement lists tracked by ``PRAGMA user_version``.
  Append new migrations; never edit one that has shipped.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


class DatabaseError(Exception):
    """Raised for unrecoverable database setup problems (e.g. unwritable data dir)."""


MIGRATIONS: tuple[tuple[str, ...], ...] = (
    # 1: Phase 0, audit trail of every pipeline run (sync, ingest, drift, notifier).
    (
        """
        CREATE TABLE sync_runs (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            run_type      TEXT NOT NULL,
            snapshot_date TEXT,
            started_at    TEXT NOT NULL,
            finished_at   TEXT,
            status        TEXT NOT NULL CHECK (status IN ('running', 'success', 'failed')),
            summary_json  TEXT,
            error         TEXT
        )
        """,
        "CREATE INDEX ix_sync_runs_type_started ON sync_runs (run_type, started_at)",
    ),
    # 2: Phase 1, daily ADO baseline snapshots (idempotent per snapshot_date).
    (
        """
        CREATE TABLE team_snapshots (
            snapshot_date       TEXT NOT NULL,
            team_id             TEXT NOT NULL,
            team_name           TEXT NOT NULL,
            matched_values_json TEXT NOT NULL,
            captured_at         TEXT NOT NULL,
            PRIMARY KEY (snapshot_date, team_id)
        )
        """,
        """
        CREATE TABLE roster_snapshots (
            snapshot_date     TEXT NOT NULL,
            email             TEXT NOT NULL,
            display_name      TEXT NOT NULL,
            role              TEXT NOT NULL CHECK (role IN ('Dev', 'QA', 'Member')),
            source            TEXT NOT NULL CHECK (source IN ('team', 'assignee', 'team+assignee')),
            teams_json        TEXT NOT NULL,
            active_item_count INTEGER NOT NULL,
            captured_at       TEXT NOT NULL,
            PRIMARY KEY (snapshot_date, email)
        )
        """,
        """
        CREATE TABLE work_item_snapshots (
            snapshot_date     TEXT NOT NULL,
            work_item_id      INTEGER NOT NULL,
            title             TEXT NOT NULL,
            work_item_type    TEXT NOT NULL,
            state             TEXT NOT NULL,
            assigned_to_email TEXT,
            assigned_to_name  TEXT,
            area_path         TEXT,
            iteration_path    TEXT,
            activity          TEXT,
            remaining_work    REAL,
            original_estimate REAL,
            completed_work    REAL,
            story_points      REAL,
            priority          INTEGER,
            target_date       TEXT,
            target_date_field TEXT,
            changed_date      TEXT,
            created_date      TEXT,
            captured_at       TEXT NOT NULL,
            PRIMARY KEY (snapshot_date, work_item_id)
        )
        """,
        "CREATE INDEX ix_wis_assignee ON work_item_snapshots (assigned_to_email, snapshot_date)",
        "CREATE INDEX ix_wis_item ON work_item_snapshots (work_item_id, snapshot_date)",
    ),
    # 3: Phase 2, deterministic drift alerts and the Daily Lead Calibration Digest.
    #    member_email '' = unassigned item; work_item_id 0 = member-level alert (e.g. WIP inflation).
    #    Sentinels instead of NULL keep the UNIQUE key effective (SQLite treats NULLs as distinct).
    (
        """
        CREATE TABLE drift_alerts (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            snapshot_date TEXT NOT NULL,
            alert_type    TEXT NOT NULL CHECK (alert_type IN
                              ('stall', 'wip_inflation', 'deadline_risk', 'focus_deviation', 'silent_slippage')),
            severity      TEXT NOT NULL CHECK (severity IN ('low', 'medium', 'high')),
            member_email  TEXT NOT NULL DEFAULT '',
            work_item_id  INTEGER NOT NULL DEFAULT 0,
            summary       TEXT NOT NULL,
            details_json  TEXT NOT NULL,
            created_at    TEXT NOT NULL,
            updated_at    TEXT NOT NULL,
            UNIQUE (snapshot_date, alert_type, member_email, work_item_id)
        )
        """,
        "CREATE INDEX ix_drift_alerts_member ON drift_alerts (member_email, snapshot_date)",
        """
        CREATE TABLE digests (
            digest_date  TEXT PRIMARY KEY,
            payload_json TEXT NOT NULL,
            markdown     TEXT NOT NULL,
            html         TEXT NOT NULL,
            created_at   TEXT NOT NULL
        )
        """,
    ),
)

LATEST_SCHEMA_VERSION = len(MIGRATIONS)

WORK_ITEM_COLUMNS: tuple[str, ...] = (
    "work_item_id",
    "title",
    "work_item_type",
    "state",
    "assigned_to_email",
    "assigned_to_name",
    "area_path",
    "iteration_path",
    "activity",
    "remaining_work",
    "original_estimate",
    "completed_work",
    "story_points",
    "priority",
    "target_date",
    "target_date_field",
    "changed_date",
    "created_date",
)


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# --------------------------------------------------------------------------- connections


def connect(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA synchronous = NORMAL")
    except (OSError, sqlite3.OperationalError) as exc:
        raise DatabaseError(
            f"Cannot open SQLite database at {path}: {exc}. "
            "Check that the data directory exists and is writable by the container user "
            "(see APP_UID/APP_GID in docker-compose.yml)."
        ) from exc
    return conn


@contextmanager
def session(db_path: str | Path) -> Iterator[sqlite3.Connection]:
    conn = connect(db_path)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """``BEGIN IMMEDIATE`` … ``COMMIT``; rolls back on any exception."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def schema_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def init_db(db_path: str | Path) -> int:
    """Create or migrate the database to ``LATEST_SCHEMA_VERSION``. Idempotent."""
    with session(db_path) as conn, transaction(conn):
        current = schema_version(conn)  # read under the write lock, so concurrent inits are safe
        if current > LATEST_SCHEMA_VERSION:
            raise DatabaseError(
                f"Database schema version {current} is newer than this build "
                f"({LATEST_SCHEMA_VERSION}); refusing to downgrade."
            )
        for version in range(current + 1, LATEST_SCHEMA_VERSION + 1):
            for statement in MIGRATIONS[version - 1]:
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {version}")
        return LATEST_SCHEMA_VERSION


def ping(db_path: str | Path) -> int:
    """Lightweight health probe; returns the schema version."""
    with session(db_path) as conn:
        conn.execute("SELECT 1").fetchone()
        return schema_version(conn)


# --------------------------------------------------------------------------- sync runs


def start_run(conn: sqlite3.Connection, run_type: str, snapshot_date: str | None, started_at: str) -> int:
    cur = conn.execute(
        "INSERT INTO sync_runs (run_type, snapshot_date, started_at, status) VALUES (?, ?, ?, 'running')",
        (run_type, snapshot_date, started_at),
    )
    return int(cur.lastrowid)


def finish_run(
    conn: sqlite3.Connection,
    run_id: int,
    *,
    status: str,
    finished_at: str,
    summary: Mapping[str, Any] | None = None,
    error: str | None = None,
) -> None:
    conn.execute(
        "UPDATE sync_runs SET status = ?, finished_at = ?, summary_json = ?, error = ? WHERE id = ?",
        (status, finished_at, json.dumps(summary) if summary is not None else None, error, run_id),
    )


def _run_row(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    summary_json = item.pop("summary_json")
    item["summary"] = json.loads(summary_json) if summary_json else None
    return item


def latest_run(
    conn: sqlite3.Connection, run_type: str, *, snapshot_date: str | None = None, status: str = "success"
) -> dict[str, Any] | None:
    """Most recent run of ``run_type`` with ``status`` (optionally for one ``snapshot_date``)."""
    sql = "SELECT * FROM sync_runs WHERE run_type = ? AND status = ?"
    params: list[Any] = [run_type, status]
    if snapshot_date is not None:
        sql += " AND snapshot_date = ?"
        params.append(snapshot_date)
    row = conn.execute(sql + " ORDER BY id DESC LIMIT 1", params).fetchone()
    return _run_row(row) if row else None


def recent_runs(conn: sqlite3.Connection, run_type: str | None = None, limit: int = 10) -> list[dict[str, Any]]:
    sql = "SELECT * FROM sync_runs"
    params: list[Any] = []
    if run_type:
        sql += " WHERE run_type = ?"
        params.append(run_type)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    return [_run_row(row) for row in conn.execute(sql, params)]


# --------------------------------------------------------------------------- ADO snapshots


def replace_ado_snapshot(
    conn: sqlite3.Connection,
    snapshot_date: str,
    *,
    teams: Sequence[Mapping[str, Any]],
    roster: Sequence[Mapping[str, Any]],
    work_items: Sequence[Mapping[str, Any]],
    captured_at: str,
) -> None:
    """Replace one day's ADO snapshot (re-running a sync is idempotent).

    Must be called inside ``transaction(conn)`` so the delete + inserts (and the caller's
    run-status update) commit atomically.
    """
    if not conn.in_transaction:
        raise RuntimeError("replace_ado_snapshot() must run inside db.transaction()")
    for table in ("team_snapshots", "roster_snapshots", "work_item_snapshots"):
        conn.execute(f"DELETE FROM {table} WHERE snapshot_date = ?", (snapshot_date,))  # noqa: S608
    conn.executemany(
        "INSERT INTO team_snapshots (snapshot_date, team_id, team_name, matched_values_json, captured_at) "
        "VALUES (?, ?, ?, ?, ?)",
        [
            (snapshot_date, t["team_id"], t["team_name"], json.dumps(list(t["matched_values"])), captured_at)
            for t in teams
        ],
    )
    conn.executemany(
        "INSERT INTO roster_snapshots (snapshot_date, email, display_name, role, source, teams_json, "
        "active_item_count, captured_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                snapshot_date,
                m["email"],
                m["display_name"],
                m["role"],
                m["source"],
                json.dumps(list(m["teams"])),
                m["active_item_count"],
                captured_at,
            )
            for m in roster
        ],
    )
    cols = ", ".join(WORK_ITEM_COLUMNS)
    marks = ", ".join("?" for _ in WORK_ITEM_COLUMNS)
    conn.executemany(
        f"INSERT INTO work_item_snapshots (snapshot_date, {cols}, captured_at) "  # noqa: S608
        f"VALUES (?, {marks}, ?)",
        [(snapshot_date, *(w.get(c) for c in WORK_ITEM_COLUMNS), captured_at) for w in work_items],
    )


def latest_snapshot_date(conn: sqlite3.Connection) -> str | None:
    """Most recent day with a *successful* ADO sync (empty snapshots still count)."""
    row = conn.execute(
        "SELECT MAX(snapshot_date) FROM sync_runs WHERE run_type = 'ado_sync' AND status = 'success'"
    ).fetchone()
    return row[0] if row and row[0] else None


def list_snapshot_dates(conn: sqlite3.Connection) -> list[str]:
    return [
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT snapshot_date FROM sync_runs "
            "WHERE run_type = 'ado_sync' AND status = 'success' ORDER BY snapshot_date"
        )
    ]


def list_teams(conn: sqlite3.Connection, snapshot_date: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT team_id, team_name, matched_values_json FROM team_snapshots "
        "WHERE snapshot_date = ? ORDER BY team_name COLLATE NOCASE",
        (snapshot_date,),
    )
    return [
        {"team_id": r["team_id"], "team_name": r["team_name"], "matched_values": json.loads(r["matched_values_json"])}
        for r in rows
    ]


def list_roster(conn: sqlite3.Connection, snapshot_date: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT email, display_name, role, source, teams_json, active_item_count FROM roster_snapshots "
        "WHERE snapshot_date = ? ORDER BY display_name COLLATE NOCASE, email",
        (snapshot_date,),
    )
    result = []
    for r in rows:
        item = dict(r)
        item["teams"] = json.loads(item.pop("teams_json"))
        result.append(item)
    return result


def list_work_items(conn: sqlite3.Connection, snapshot_date: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        f"SELECT {', '.join(WORK_ITEM_COLUMNS)} FROM work_item_snapshots "  # noqa: S608
        "WHERE snapshot_date = ? "
        "ORDER BY (target_date IS NULL) DESC, target_date, assigned_to_name COLLATE NOCASE, work_item_id",
        (snapshot_date,),
    )
    return [dict(r) for r in rows]



def work_item_history(conn: sqlite3.Connection, snapshot_date: str) -> dict[int, list[dict[str, Any]]]:
    """Progress-relevant snapshot rows (oldest first, up to ``snapshot_date``) of that day's items."""
    rows = conn.execute(
        "SELECT work_item_id, snapshot_date, state, remaining_work, changed_date, assigned_to_email "
        "FROM work_item_snapshots WHERE snapshot_date <= ? AND work_item_id IN "
        "(SELECT work_item_id FROM work_item_snapshots WHERE snapshot_date = ?) "
        "ORDER BY work_item_id, snapshot_date",
        (snapshot_date, snapshot_date),
    )
    history: dict[int, list[dict[str, Any]]] = {}
    for r in rows:
        history.setdefault(r["work_item_id"], []).append(dict(r))
    return history


# --------------------------------------------------------------------------- drift alerts & digests


def _alert_key(alert: Mapping[str, Any]) -> tuple[str, str, int]:
    return (alert["alert_type"], alert.get("member_email") or "", int(alert.get("work_item_id") or 0))


def upsert_drift_alerts(
    conn: sqlite3.Connection,
    snapshot_date: str,
    alerts: Sequence[Mapping[str, Any]],
    *,
    alert_types: Sequence[str],
    now: str,
) -> None:
    """Make ``alert_types`` alerts for ``snapshot_date`` exactly ``alerts``.

    Alerts that are still present keep their row id (re-evaluation is idempotent and later
    notification audits can reference ids); alerts that no longer apply are deleted. Alert types
    owned by other pipelines (e.g. Phase 3 standup reconciliation) are left untouched.
    Must be called inside ``transaction(conn)``.
    """
    if not conn.in_transaction:
        raise RuntimeError("upsert_drift_alerts() must run inside db.transaction()")
    wanted = {_alert_key(a): a for a in alerts}
    if len(wanted) != len(alerts):
        raise ValueError("duplicate drift alerts for the same (type, member, work item)")
    marks = ", ".join("?" for _ in alert_types)
    existing = conn.execute(
        f"SELECT id, alert_type, member_email, work_item_id FROM drift_alerts "  # noqa: S608
        f"WHERE snapshot_date = ? AND alert_type IN ({marks})",
        (snapshot_date, *alert_types),
    ).fetchall()
    stale = [r["id"] for r in existing if (r["alert_type"], r["member_email"], r["work_item_id"]) not in wanted]
    conn.executemany("DELETE FROM drift_alerts WHERE id = ?", [(i,) for i in stale])
    conn.executemany(
        "INSERT INTO drift_alerts (snapshot_date, alert_type, severity, member_email, work_item_id, summary, "
        "details_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT (snapshot_date, alert_type, member_email, work_item_id) DO UPDATE SET "
        "severity = excluded.severity, summary = excluded.summary, details_json = excluded.details_json, "
        "updated_at = excluded.updated_at",
        [
            (snapshot_date, key[0], a["severity"], key[1], key[2], a["summary"],
             json.dumps(a.get("details") or {}, sort_keys=True), now, now)
            for key, a in wanted.items()
        ],
    )


def list_drift_alerts(conn: sqlite3.Connection, snapshot_date: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM drift_alerts WHERE snapshot_date = ? ORDER BY "
        "CASE severity WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END, alert_type, member_email, work_item_id",
        (snapshot_date,),
    )
    result = []
    for r in rows:
        item = dict(r)
        item["details"] = json.loads(item.pop("details_json"))
        item["member_email"] = item["member_email"] or None
        item["work_item_id"] = item["work_item_id"] or None
        result.append(item)
    return result


def save_digest(
    conn: sqlite3.Connection,
    digest_date: str,
    *,
    payload: Mapping[str, Any],
    markdown: str,
    html: str,
    created_at: str,
) -> None:
    conn.execute(
        "INSERT INTO digests (digest_date, payload_json, markdown, html, created_at) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT (digest_date) DO UPDATE SET payload_json = excluded.payload_json, "
        "markdown = excluded.markdown, html = excluded.html, created_at = excluded.created_at",
        (digest_date, json.dumps(payload, sort_keys=True), markdown, html, created_at),
    )


def get_digest(conn: sqlite3.Connection, digest_date: str | None = None) -> dict[str, Any] | None:
    """The digest for ``digest_date``, or the most recent one when omitted."""
    if digest_date is None:
        row = conn.execute("SELECT * FROM digests ORDER BY digest_date DESC LIMIT 1").fetchone()
    else:
        row = conn.execute("SELECT * FROM digests WHERE digest_date = ?", (digest_date,)).fetchone()
    if row is None:
        return None
    item = dict(row)
    item["payload"] = json.loads(item.pop("payload_json"))
    return item
