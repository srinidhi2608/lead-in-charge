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


def recent_runs(conn: sqlite3.Connection, run_type: str | None = None, limit: int = 10) -> list[dict[str, Any]]:
    sql = "SELECT * FROM sync_runs"
    params: list[Any] = []
    if run_type:
        sql += " WHERE run_type = ?"
        params.append(run_type)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    rows = []
    for row in conn.execute(sql, params):
        item = dict(row)
        item["summary"] = json.loads(item.pop("summary_json")) if row["summary_json"] else None
        rows.append(item)
    return rows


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
