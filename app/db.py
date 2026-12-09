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
from collections.abc import Iterable, Iterator, Mapping, Sequence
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
    # 4: Phase 3, Circleback standup meetings and per-member LLM reconciliations.
    #    content_sha256 changes when Circleback re-delivers edited notes, which re-queues the
    #    meeting's reconciliations; an unchanged re-delivery is a no-op (dedupe on meeting id).
    (
        """
        CREATE TABLE circleback_meetings (
            meeting_id        TEXT PRIMARY KEY,
            name              TEXT NOT NULL,
            started_at        TEXT,
            meeting_date      TEXT NOT NULL,
            source            TEXT NOT NULL CHECK (source IN ('api_poll', 'webhook', 'file')),
            url               TEXT,
            remote_updated_at TEXT,
            attendees_json    TEXT NOT NULL,
            notes             TEXT NOT NULL,
            action_items_json TEXT NOT NULL,
            transcript_json   TEXT NOT NULL,
            content_sha256    TEXT NOT NULL,
            ingested_at       TEXT NOT NULL,
            updated_at        TEXT NOT NULL
        )
        """,
        "CREATE INDEX ix_cb_meetings_date ON circleback_meetings (meeting_date)",
        """
        CREATE TABLE standup_reconciliations (
            id                    INTEGER PRIMARY KEY AUTOINCREMENT,
            meeting_id            TEXT NOT NULL REFERENCES circleback_meetings (meeting_id) ON DELETE CASCADE,
            member_email          TEXT NOT NULL,
            meeting_date          TEXT NOT NULL,
            snapshot_date         TEXT NOT NULL,
            match_method          TEXT NOT NULL,
            matched_items_json    TEXT NOT NULL,
            unplanned_work_json   TEXT NOT NULL,
            blockers_json         TEXT NOT NULL,
            off_board_ratio       REAL,
            dropped_item_ids_json TEXT NOT NULL,
            llm_provider          TEXT NOT NULL,
            llm_model             TEXT NOT NULL,
            llm_mode              TEXT NOT NULL CHECK (llm_mode IN ('local', 'external')),
            attempts              INTEGER NOT NULL,
            status                TEXT NOT NULL CHECK (status IN ('success', 'failed')),
            error                 TEXT,
            meeting_sha256        TEXT NOT NULL,
            created_at            TEXT NOT NULL,
            updated_at            TEXT NOT NULL,
            UNIQUE (meeting_id, member_email)
        )
        """,
        "CREATE INDEX ix_recon_member ON standup_reconciliations (member_email, meeting_date)",
        "CREATE INDEX ix_recon_snapshot ON standup_reconciliations (snapshot_date)",
    ),
    # 5: Phase 4, audit of every notifier decision: digests saved, previews, drafts, sends and refusals.
    #    Cooldowns are computed from these rows ('sent' for sends, 'drafted' for drafts).
    (
        """
        CREATE TABLE notification_audit (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id            INTEGER,
            created_at        TEXT NOT NULL,
            snapshot_date     TEXT,
            notification_type TEXT NOT NULL CHECK (notification_type IN ('member_checkin', 'lead_digest')),
            mode              TEXT NOT NULL CHECK (mode IN ('calibration', 'leave_draft', 'leave_send', 'dry_run')),
            recipient_email   TEXT NOT NULL,
            cc_json           TEXT NOT NULL,
            subject           TEXT NOT NULL,
            body              TEXT NOT NULL,
            graph_message_id  TEXT,
            status            TEXT NOT NULL CHECK (status IN ('saved', 'dry_run', 'drafted', 'sent', 'blocked',
                                                              'skipped', 'skipped_cooldown', 'failed')),
            reason            TEXT,
            alert_ids_json    TEXT NOT NULL
        )
        """,
        "CREATE INDEX ix_notify_recipient ON notification_audit (recipient_email, status, created_at)",
        "CREATE INDEX ix_notify_created ON notification_audit (created_at)",
    ),
    # 6: target dates the lead set in the downloaded work-item sheet. They take precedence over ADO's own
    #    target-date fields when work items are read (list_work_items); ADO and the snapshots are never changed.
    (
        """
        CREATE TABLE manual_target_dates (
            work_item_id INTEGER PRIMARY KEY,
            target_date  TEXT NOT NULL,
            source       TEXT NOT NULL,
            updated_at   TEXT NOT NULL
        )
        """,
    ),
    # 7: the sheet now plans three milestones per work item (Dev complete, QA automation, QA sign-off). The single
    #    target date from migration 6 was the delivery date, so it becomes the QA sign-off date.
    (
        """
        CREATE TABLE manual_milestone_dates (
            work_item_id INTEGER NOT NULL,
            milestone    TEXT NOT NULL CHECK (milestone IN ('dev_complete', 'qa_automation', 'qa_signoff')),
            target_date  TEXT NOT NULL,
            source       TEXT NOT NULL,
            updated_at   TEXT NOT NULL,
            PRIMARY KEY (work_item_id, milestone)
        )
        """,
        "INSERT INTO manual_milestone_dates (work_item_id, milestone, target_date, source, updated_at) "
        "SELECT work_item_id, 'qa_signoff', target_date, source, updated_at FROM manual_target_dates",
        "DROP TABLE manual_target_dates",
    ),
    # 8: a standup extraction keeps only the work items the meeting refers to (app/services/mentions.py). The items
    #    the LLM listed without the meeting referring to them are recorded, with the version of the check passed;
    #    rows stored before this check have version 0 and are checked again without the LLM.
    (
        "ALTER TABLE standup_reconciliations ADD COLUMN unmentioned_item_ids_json TEXT NOT NULL DEFAULT '[]'",
        "ALTER TABLE standup_reconciliations ADD COLUMN mention_check INTEGER NOT NULL DEFAULT 0",
    ),
    # 9: two settings the lead changes on the dashboard. Members marked inactive (moved to another team, or left)
    #    are hidden when data is read; their snapshots, alerts and standups stay stored. A state's delivery stage
    #    set on the dashboard wins over ado.stage_states in the YAML.
    (
        """
        CREATE TABLE inactive_members (
            email     TEXT PRIMARY KEY,
            marked_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE state_stages (
            state_key  TEXT PRIMARY KEY,
            state      TEXT NOT NULL,
            stage      TEXT NOT NULL CHECK (stage IN ('dev', 'qa_automation', 'qa_signoff', 'signed_off')),
            updated_at TEXT NOT NULL
        )
        """,
    ),
    # 10: the gist of a member's week, written by the LLM from their own standup updates (weekly summaries). One row
    #     per member and week: the last attempt, with the key of the standup lines it was written from, so the same
    #     lines always show the same gist and new standups make it out of date.
    (
        """
        CREATE TABLE weekly_gists (
            member_email TEXT NOT NULL,
            week_start   TEXT NOT NULL,
            input_key    TEXT NOT NULL,
            status       TEXT NOT NULL CHECK (status IN ('success', 'failed')),
            gist_json    TEXT NOT NULL DEFAULT '{}',
            error        TEXT,
            attempts     INTEGER NOT NULL DEFAULT 0,
            llm_provider TEXT,
            llm_model    TEXT,
            llm_mode     TEXT,
            created_at   TEXT NOT NULL,
            PRIMARY KEY (member_email, week_start)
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


def snapshot_on_or_before(conn: sqlite3.Connection, day: str) -> str | None:
    """The latest successful ADO snapshot taken on or before ``day``."""
    row = conn.execute(
        "SELECT MAX(snapshot_date) FROM sync_runs WHERE run_type = 'ado_sync' AND status = 'success' "
        "AND snapshot_date <= ?",
        (day,),
    ).fetchone()
    return row[0] if row and row[0] else None


def snapshot_on_or_after(conn: sqlite3.Connection, day: str) -> str | None:
    """The earliest successful ADO snapshot taken on or after ``day``."""
    row = conn.execute(
        "SELECT MIN(snapshot_date) FROM sync_runs WHERE run_type = 'ado_sync' AND status = 'success' "
        "AND snapshot_date >= ?",
        (day,),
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


# What ``target_date_field`` says when the date came from the lead's sheet instead of an ADO field.
MANUAL_TARGET_FIELD = "Manual"
MILESTONE_KEYS: tuple[str, ...] = ("dev_complete", "qa_automation", "qa_signoff")
# One row per work item with the lead's sheet dates side by side.
_SHEET_DATES = (
    "(SELECT work_item_id, "
    + ", ".join(f"MAX(CASE WHEN milestone = '{m}' THEN target_date END) AS {m}" for m in MILESTONE_KEYS)
    + " FROM manual_milestone_dates GROUP BY work_item_id)"
)
_EFFECTIVE_TARGET = "COALESCE(m.qa_signoff, w.target_date)"


def _effective_column(column: str) -> str:
    if column == "target_date":
        return f"{_EFFECTIVE_TARGET} AS target_date"
    if column == "target_date_field":
        return (f"CASE WHEN m.qa_signoff IS NOT NULL THEN '{MANUAL_TARGET_FIELD}' "
                "ELSE w.target_date_field END AS target_date_field")
    return f"w.{column}"


def list_work_items(conn: sqlite3.Connection, snapshot_date: str) -> list[dict[str, Any]]:
    """A snapshot's work items, with the lead's sheet dates applied.

    ``target_date`` is the QA sign-off (delivery) date: the sheet's, else ADO's own target date
    (``target_date_field`` is ``"Manual"`` when it came from the sheet). ``dev_complete_date`` and
    ``qa_automation_date`` come only from the sheet.
    """
    rows = conn.execute(
        f"SELECT {', '.join(_effective_column(c) for c in WORK_ITEM_COLUMNS)}, "  # noqa: S608
        "m.dev_complete AS dev_complete_date, m.qa_automation AS qa_automation_date "
        f"FROM work_item_snapshots w LEFT JOIN {_SHEET_DATES} m USING (work_item_id) "
        f"WHERE w.snapshot_date = ? ORDER BY ({_EFFECTIVE_TARGET} IS NULL) DESC, {_EFFECTIVE_TARGET}, "
        "w.assigned_to_name COLLATE NOCASE, w.work_item_id",
        (snapshot_date,),
    )
    return [dict(r) for r in rows]


def work_item_rows(conn: sqlite3.Connection, snapshot_dates: Sequence[str]) -> dict[int, list[dict[str, Any]]]:
    """Every stored row of ``snapshot_dates``, grouped by work item (oldest snapshot first)."""
    if not snapshot_dates:
        return {}
    marks = ", ".join("?" for _ in snapshot_dates)
    rows = conn.execute(
        f"SELECT snapshot_date, {', '.join(WORK_ITEM_COLUMNS)} FROM work_item_snapshots "  # noqa: S608
        f"WHERE snapshot_date IN ({marks}) ORDER BY work_item_id, snapshot_date",
        tuple(snapshot_dates),
    )
    result: dict[int, list[dict[str, Any]]] = {}
    for r in rows:
        result.setdefault(r["work_item_id"], []).append(dict(r))
    return result


def latest_item_titles(conn: sqlite3.Connection, work_item_ids: Sequence[int]) -> dict[int, dict[str, Any]]:
    """The most recently stored title, type and state of each work item."""
    if not work_item_ids:
        return {}
    marks = ", ".join("?" for _ in work_item_ids)
    rows = conn.execute(
        "SELECT work_item_id, title, work_item_type, state FROM work_item_snapshots "  # noqa: S608
        f"WHERE work_item_id IN ({marks}) ORDER BY snapshot_date",
        tuple(work_item_ids),
    )
    return {r["work_item_id"]: dict(r) for r in rows}


def manual_milestone_dates(conn: sqlite3.Connection) -> dict[int, dict[str, dict[str, Any]]]:
    """Every date set from the lead's sheet: ``work_item_id → milestone → {target_date, source, updated_at}``."""
    result: dict[int, dict[str, dict[str, Any]]] = {}
    rows = conn.execute("SELECT work_item_id, milestone, target_date, source, updated_at FROM manual_milestone_dates "
                        "ORDER BY work_item_id, milestone")
    for r in rows:
        result.setdefault(r["work_item_id"], {})[r["milestone"]] = {
            "target_date": r["target_date"], "source": r["source"], "updated_at": r["updated_at"]}
    return result


def latest_ado_target_dates(conn: sqlite3.Connection, work_item_ids: Iterable[int]) -> dict[int, str | None]:
    """ADO's own target date in the newest snapshot that has each item; ids never synced are absent."""
    ids = sorted(set(work_item_ids))
    result: dict[int, str | None] = {}
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        marks = ", ".join("?" for _ in chunk)
        rows = conn.execute(
            "SELECT w.work_item_id, w.target_date FROM work_item_snapshots w JOIN ("  # noqa: S608
            f"SELECT work_item_id, MAX(snapshot_date) AS d FROM work_item_snapshots WHERE work_item_id IN ({marks}) "
            "GROUP BY work_item_id) latest ON latest.work_item_id = w.work_item_id AND latest.d = w.snapshot_date",
            tuple(chunk),
        )
        result.update({r["work_item_id"]: r["target_date"] for r in rows})
    return result


def save_milestone_dates(
    conn: sqlite3.Connection, *, set_dates: Mapping[tuple[int, str], str], clear: Iterable[tuple[int, str]],
    source: str, now: str,
) -> None:
    """Set or replace sheet dates (``(work item, milestone) → date``) and remove others. Run inside a transaction."""
    if not conn.in_transaction:
        raise RuntimeError("save_milestone_dates() must run inside db.transaction()")
    conn.executemany(
        "INSERT INTO manual_milestone_dates (work_item_id, milestone, target_date, source, updated_at) "
        "VALUES (?, ?, ?, ?, ?) ON CONFLICT (work_item_id, milestone) DO UPDATE SET "
        "target_date = excluded.target_date, source = excluded.source, updated_at = excluded.updated_at",
        [(wid, milestone, day, source, now) for (wid, milestone), day in sorted(set_dates.items())],
    )
    conn.executemany("DELETE FROM manual_milestone_dates WHERE work_item_id = ? AND milestone = ?", sorted(clear))


def member_directory(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """Everyone ever on a stored roster or in a stored standup: ``email → {display_name, role, last_seen}``.

    The newest roster row wins, so a renamed member shows their current name. Standup-only emails (no roster
    row) keep the email as their name.
    """
    people: dict[str, dict[str, Any]] = {}
    rows = conn.execute("SELECT email, display_name, role, snapshot_date FROM roster_snapshots ORDER BY snapshot_date")
    for r in rows:
        people[r["email"].lower()] = {"display_name": r["display_name"], "role": r["role"],
                                      "last_seen": r["snapshot_date"]}
    for r in conn.execute("SELECT DISTINCT member_email FROM standup_reconciliations"):
        people.setdefault(r["member_email"].lower(), {"display_name": r["member_email"], "role": "Member",
                                                      "last_seen": None})
    return people


# =========================================================================== dashboard settings (migration 9)


def inactive_members(conn: sqlite3.Connection) -> dict[str, str]:
    """Members the lead marked inactive: ``email (lower case) → when``."""
    return {r["email"]: r["marked_at"] for r in conn.execute("SELECT email, marked_at FROM inactive_members")}


def set_members_active(conn: sqlite3.Connection, changes: Mapping[str, bool], *, now: str) -> None:
    """Mark members active (``True``) or inactive (``False``). Run inside a transaction."""
    if not conn.in_transaction:
        raise RuntimeError("set_members_active() must run inside db.transaction()")
    for email, active in sorted(changes.items()):
        key = email.strip().lower()
        if active:
            conn.execute("DELETE FROM inactive_members WHERE email = ?", (key,))
        else:  # keep the first date it was marked
            conn.execute("INSERT OR IGNORE INTO inactive_members (email, marked_at) VALUES (?, ?)", (key, now))


def state_stages(conn: sqlite3.Connection) -> dict[str, dict[str, str]]:
    """Stages set on the dashboard: ``state (case-folded) → {state, stage, updated_at}``."""
    rows = conn.execute("SELECT state_key, state, stage, updated_at FROM state_stages ORDER BY state_key")
    return {r["state_key"]: {"state": r["state"], "stage": r["stage"], "updated_at": r["updated_at"]} for r in rows}


def save_state_stages(
    conn: sqlite3.Connection, *, set_stages: Mapping[str, str], clear: Iterable[str], now: str
) -> None:
    """Set the stage of some ADO states (``state → stage``) and remove others (by state). Run inside a transaction."""
    if not conn.in_transaction:
        raise RuntimeError("save_state_stages() must run inside db.transaction()")
    conn.executemany(
        "INSERT INTO state_stages (state_key, state, stage, updated_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT (state_key) DO UPDATE SET state = excluded.state, stage = excluded.stage, "
        "updated_at = excluded.updated_at",
        [(state.strip().casefold(), state.strip(), stage, now) for state, stage in sorted(set_stages.items())],
    )
    conn.executemany("DELETE FROM state_stages WHERE state_key = ?",
                     [(state.strip().casefold(),) for state in sorted(clear)])


# =========================================================================== weekly gists (migration 10)

_GIST_COLUMNS = ("member_email", "week_start", "input_key", "status", "gist_json", "error", "attempts",
                 "llm_provider", "llm_model", "llm_mode", "created_at")


def weekly_gists(conn: sqlite3.Connection, week_start: str) -> dict[str, dict[str, Any]]:
    """The stored gists of one week: ``member email → row`` with ``gist`` parsed from JSON."""
    rows = conn.execute(f"SELECT {', '.join(_GIST_COLUMNS)} FROM weekly_gists WHERE week_start = ?", (week_start,))
    out = {}
    for r in rows:
        row = dict(r)
        try:
            row["gist"] = json.loads(row.pop("gist_json") or "{}")
        except ValueError:
            row["gist"] = {}
        out[row["member_email"]] = row
    return out


def save_weekly_gist(conn: sqlite3.Connection, row: Mapping[str, Any]) -> None:
    """Store a member's gist for a week, replacing the previous attempt. Run inside a transaction."""
    if not conn.in_transaction:
        raise RuntimeError("save_weekly_gist() must run inside db.transaction()")
    values = {**{c: None for c in _GIST_COLUMNS}, **row,
              "member_email": str(row["member_email"]).lower(),
              "gist_json": json.dumps(row.get("gist") or {}, ensure_ascii=False, sort_keys=True)}
    conn.execute(
        f"INSERT OR REPLACE INTO weekly_gists ({', '.join(_GIST_COLUMNS)}) "
        f"VALUES ({', '.join('?' for _ in _GIST_COLUMNS)})",
        [values[c] if c != "attempts" else int(values[c] or 0) for c in _GIST_COLUMNS],
    )


def first_data_date(conn: sqlite3.Connection) -> str | None:
    """The earliest day with a successful ADO snapshot or a stored meeting."""
    row = conn.execute(
        "SELECT MIN(d) FROM (SELECT MIN(snapshot_date) AS d FROM sync_runs WHERE run_type = 'ado_sync' "
        "AND status = 'success' UNION ALL SELECT MIN(meeting_date) FROM circleback_meetings)"
    ).fetchone()
    return row[0] if row and row[0] else None


def backup(db_path: str | Path, target: str | Path) -> Path:
    """Copy the database to ``target`` with SQLite's online backup (consistent while the app is running)."""
    source_path, target_path = Path(db_path), Path(target)
    if not source_path.is_file():
        raise DatabaseError(f"No database at {source_path}: nothing to back up.")
    if target_path.exists():
        raise DatabaseError(f"{target_path} already exists; choose another file name.")
    # A backup holds team data: a folder this creates, and the file, are private to the owner whatever the umask.
    if not target_path.parent.exists():
        target_path.parent.mkdir(parents=True)
        target_path.parent.chmod(0o700)
    target_path.touch(mode=0o600, exist_ok=False)
    target_path.chmod(0o600)
    source = connect(source_path)
    try:
        destination = sqlite3.connect(str(target_path))
        try:
            source.backup(destination)
        finally:
            destination.close()
    except BaseException:
        target_path.unlink(missing_ok=True)  # never leave a partial backup that looks complete
        raise
    finally:
        source.close()
    return target_path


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
    """A snapshot's stored alerts, without those of members marked inactive (the rows themselves stay)."""
    rows = conn.execute(
        "SELECT * FROM drift_alerts WHERE snapshot_date = ? "
        "AND lower(member_email) NOT IN (SELECT email FROM inactive_members) ORDER BY "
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


# --------------------------------------------------------------------------- Circleback standups (Phase 3)

_MEETING_JSON_COLUMNS = ("attendees", "action_items", "transcript")
_RECON_JSON_COLUMNS = ("matched_items", "unplanned_work", "blockers", "dropped_item_ids", "unmentioned_item_ids")


def meeting_versions(conn: sqlite3.Connection, meeting_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    """``remote_updated_at`` and ``content_sha256`` of already-stored meetings (dedupe before fetching)."""
    if not meeting_ids:
        return {}
    marks = ", ".join("?" for _ in meeting_ids)
    rows = conn.execute(
        f"SELECT meeting_id, remote_updated_at, content_sha256 FROM circleback_meetings "  # noqa: S608
        f"WHERE meeting_id IN ({marks})",
        tuple(meeting_ids),
    )
    return {r["meeting_id"]: dict(r) for r in rows}


def upsert_meeting(conn: sqlite3.Connection, meeting: Mapping[str, Any], *, now: str) -> str:
    """Store a meeting; returns ``'new'``, ``'updated'`` (content changed) or ``'unchanged'``."""
    existing = conn.execute(
        "SELECT content_sha256 FROM circleback_meetings WHERE meeting_id = ?", (meeting["meeting_id"],)
    ).fetchone()
    if existing is not None and existing["content_sha256"] == meeting["content_sha256"]:
        conn.execute(
            "UPDATE circleback_meetings SET remote_updated_at = ? WHERE meeting_id = ?",
            (meeting.get("remote_updated_at"), meeting["meeting_id"]),
        )
        return "unchanged"
    values = (
        meeting["meeting_id"], meeting["name"], meeting.get("started_at"), meeting["meeting_date"],
        meeting["source"], meeting.get("url"), meeting.get("remote_updated_at"),
        json.dumps(meeting.get("attendees") or [], sort_keys=True),
        meeting.get("notes") or "",
        json.dumps(meeting.get("action_items") or [], sort_keys=True),
        json.dumps(meeting.get("transcript") or [], sort_keys=True),
        meeting["content_sha256"], now, now,
    )
    conn.execute(
        "INSERT INTO circleback_meetings (meeting_id, name, started_at, meeting_date, source, url, "
        "remote_updated_at, attendees_json, notes, action_items_json, transcript_json, content_sha256, "
        "ingested_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT (meeting_id) DO UPDATE SET name = excluded.name, started_at = excluded.started_at, "
        "meeting_date = excluded.meeting_date, source = excluded.source, url = excluded.url, "
        "remote_updated_at = excluded.remote_updated_at, attendees_json = excluded.attendees_json, "
        "notes = excluded.notes, action_items_json = excluded.action_items_json, "
        "transcript_json = excluded.transcript_json, content_sha256 = excluded.content_sha256, "
        "updated_at = excluded.updated_at",
        values,
    )
    return "new" if existing is None else "updated"


def _meeting_row(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    for col in _MEETING_JSON_COLUMNS:
        item[col] = json.loads(item.pop(f"{col}_json"))
    return item


def get_meeting(conn: sqlite3.Connection, meeting_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM circleback_meetings WHERE meeting_id = ?", (meeting_id,)).fetchone()
    return _meeting_row(row) if row else None


def list_meetings(
    conn: sqlite3.Connection, *, since_date: str | None = None, limit: int | None = None
) -> list[dict[str, Any]]:
    """Meetings on or after ``since_date`` (newest first)."""
    sql = "SELECT * FROM circleback_meetings"
    params: list[Any] = []
    if since_date:
        sql += " WHERE meeting_date >= ?"
        params.append(since_date)
    sql += " ORDER BY meeting_date DESC, started_at DESC, meeting_id"
    if limit:
        sql += " LIMIT ?"
        params.append(limit)
    return [_meeting_row(r) for r in conn.execute(sql, params)]


def reconciliation_state(conn: sqlite3.Connection, meeting_id: str) -> dict[str, dict[str, Any]]:
    """``member_email → {status, meeting_sha256}`` for one meeting (decides what to re-run)."""
    rows = conn.execute(
        "SELECT member_email, status, meeting_sha256 FROM standup_reconciliations WHERE meeting_id = ?",
        (meeting_id,),
    )
    return {r["member_email"]: dict(r) for r in rows}


def save_reconciliation(conn: sqlite3.Connection, rec: Mapping[str, Any], *, now: str) -> None:
    """Insert or replace the reconciliation of one (meeting, member)."""
    conn.execute(
        "INSERT INTO standup_reconciliations (meeting_id, member_email, meeting_date, snapshot_date, match_method, "
        "matched_items_json, unplanned_work_json, blockers_json, off_board_ratio, dropped_item_ids_json, "
        "unmentioned_item_ids_json, mention_check, llm_provider, llm_model, llm_mode, attempts, status, error, "
        "meeting_sha256, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT (meeting_id, member_email) DO UPDATE SET meeting_date = excluded.meeting_date, "
        "snapshot_date = excluded.snapshot_date, match_method = excluded.match_method, "
        "matched_items_json = excluded.matched_items_json, unplanned_work_json = excluded.unplanned_work_json, "
        "blockers_json = excluded.blockers_json, off_board_ratio = excluded.off_board_ratio, "
        "dropped_item_ids_json = excluded.dropped_item_ids_json, "
        "unmentioned_item_ids_json = excluded.unmentioned_item_ids_json, mention_check = excluded.mention_check, "
        "llm_provider = excluded.llm_provider, "
        "llm_model = excluded.llm_model, llm_mode = excluded.llm_mode, attempts = excluded.attempts, "
        "status = excluded.status, error = excluded.error, meeting_sha256 = excluded.meeting_sha256, "
        "updated_at = excluded.updated_at",
        (
            rec["meeting_id"], rec["member_email"], rec["meeting_date"], rec["snapshot_date"], rec["match_method"],
            json.dumps(rec.get("matched_items") or []),
            json.dumps(rec.get("unplanned_work") or []),
            json.dumps(rec.get("blockers") or []),
            rec.get("off_board_ratio"),
            json.dumps(rec.get("dropped_item_ids") or []),
            json.dumps(rec.get("unmentioned_item_ids") or []),
            int(rec.get("mention_check") or 0),
            rec["llm_provider"], rec["llm_model"], rec["llm_mode"], rec["attempts"], rec["status"],
            rec.get("error"), rec["meeting_sha256"], now, now,
        ),
    )


def list_reconciliations(
    conn: sqlite3.Connection,
    *,
    member_email: str | None = None,
    snapshot_date: str | None = None,
    since_date: str | None = None,
    until_date: str | None = None,
    status: str | None = None,
    mention_check_below: int | None = None,
) -> list[dict[str, Any]]:
    """Reconciliations joined with their meeting's name and start time, oldest first."""
    clauses, params = [], []
    for column, value, op in (
        ("r.member_email", member_email, "="), ("r.snapshot_date", snapshot_date, "="),
        ("r.meeting_date", since_date, ">="), ("r.meeting_date", until_date, "<="), ("r.status", status, "="),
        ("r.mention_check", mention_check_below, "<"),
    ):
        if value is not None:
            clauses.append(f"{column} {op} ?")
            params.append(value)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        "SELECT r.*, m.name AS meeting_name, m.started_at AS meeting_started_at, m.url AS meeting_url "
        "FROM standup_reconciliations r JOIN circleback_meetings m USING (meeting_id) "  # noqa: S608
        f"{where} ORDER BY r.meeting_date, m.started_at, r.meeting_id, r.member_email",
        params,
    )
    result = []
    for r in rows:
        item = dict(r)
        for col in _RECON_JSON_COLUMNS:
            item[col] = json.loads(item.pop(f"{col}_json"))
        result.append(item)
    return result


def update_reconciliation_mentions(
    conn: sqlite3.Connection, rec_id: int, *, matched_items: Sequence[Mapping[str, Any]],
    unmentioned_item_ids: Sequence[int], mention_check: int, now: str,
) -> None:
    """Store the outcome of the mention check for one stored extraction (no LLM involved)."""
    conn.execute(
        "UPDATE standup_reconciliations SET matched_items_json = ?, unmentioned_item_ids_json = ?, "
        "mention_check = ?, updated_at = ? WHERE id = ?",
        (json.dumps(list(matched_items)), json.dumps(sorted(set(unmentioned_item_ids))), mention_check, now, rec_id),
    )


def item_progress_rows(
    conn: sqlite3.Connection, work_item_ids: Sequence[int], from_date: str, to_date: str
) -> dict[int, list[dict[str, Any]]]:
    """State and effort of ``work_item_ids`` in every snapshot within ``[from_date, to_date]``, oldest first."""
    if not work_item_ids:
        return {}
    marks = ", ".join("?" for _ in work_item_ids)
    rows = conn.execute(
        "SELECT work_item_id, snapshot_date, state, remaining_work, completed_work, assigned_to_email "
        f"FROM work_item_snapshots WHERE snapshot_date BETWEEN ? AND ? AND work_item_id IN ({marks}) "  # noqa: S608
        "ORDER BY work_item_id, snapshot_date",
        (from_date, to_date, *work_item_ids),
    )
    result: dict[int, list[dict[str, Any]]] = {}
    for r in rows:
        result.setdefault(r["work_item_id"], []).append(dict(r))
    return result


# --------------------------------------------------------------------------- notifications (Phase 4)

AUDIT_STATUSES = ("saved", "dry_run", "drafted", "sent", "blocked", "skipped", "skipped_cooldown", "failed")


def insert_notification(conn: sqlite3.Connection, row: Mapping[str, Any]) -> int:
    cur = conn.execute(
        "INSERT INTO notification_audit (run_id, created_at, snapshot_date, notification_type, mode, recipient_email, "
        "cc_json, subject, body, graph_message_id, status, reason, alert_ids_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            row.get("run_id"), row["created_at"], row.get("snapshot_date"), row["notification_type"], row["mode"],
            row["recipient_email"].lower(), json.dumps(list(row.get("cc") or [])), row["subject"], row["body"],
            row.get("graph_message_id"), row["status"], row.get("reason"),
            json.dumps(sorted(row.get("alert_ids") or [])),
        ),
    )
    return int(cur.lastrowid)


def _notification_row(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item["cc"] = json.loads(item.pop("cc_json"))
    item["alert_ids"] = json.loads(item.pop("alert_ids_json"))
    return item


def last_notification_at(conn: sqlite3.Connection, recipient_email: str, status: str) -> str | None:
    """When ``recipient_email`` last had a notification with ``status`` (drives the cooldowns)."""
    row = conn.execute(
        "SELECT MAX(created_at) FROM notification_audit WHERE recipient_email = ? AND status = ? "
        "AND notification_type = 'member_checkin'",
        (recipient_email.lower(), status),
    ).fetchone()
    return row[0] if row and row[0] else None


def digest_saved(conn: sqlite3.Connection, snapshot_date: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM notification_audit WHERE notification_type = 'lead_digest' AND status = 'saved' "
        "AND snapshot_date = ? LIMIT 1",
        (snapshot_date,),
    ).fetchone()
    return row is not None


def list_notifications(
    conn: sqlite3.Connection, *, limit: int = 200, status: str | None = None, recipient_email: str | None = None,
) -> list[dict[str, Any]]:
    """Newest first."""
    sql, params = "SELECT * FROM notification_audit WHERE 1 = 1", []
    if status:
        sql += " AND status = ?"
        params.append(status)
    if recipient_email:
        sql += " AND recipient_email = ?"
        params.append(recipient_email.lower())
    sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
    params.append(limit)
    return [_notification_row(r) for r in conn.execute(sql, params)]

