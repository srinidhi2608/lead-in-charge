"""The mention check: a work item counts as talked about in a standup only if the meeting refers to it.

A model handed the member's item list tends to return every item as "matched". These tests pin the plain rules
that decide what is kept (id or a distinctive title word in the meeting text, and a summary that does not say
"not mentioned"), and that every path applies them: new extractions, extractions stored before the check (at
app start, without the LLM) and the Standups tab.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from app import db
from app.config import Secrets
from app.services import mentions as mn
from app.services import reconciler as rc
from app.services.standup_ingest import run_circleback_ingest

from .test_phase2_drift import ALEX, BLAIR, MON, changed_on, put_snapshot, wi
from .test_phase3_circleback_llm import ScriptedLLM, _app, at, cfg_cb, meeting, recs

TITLES = {
    11: "Automation: checkout payment retry",
    12: "Automation: refund report export",
    13: "Automation: login SSO",
    14: "Automation: fraud rules",
    15: "Item 15",
    16: "User authentication endpoint",
}
NOTES = """## Updates
- Priya finished automation for the payment retries and started on the refund reports. Blocked on test data.
- Also looked at story 15 briefly. Auth work is pending.
- Next standup on 2026-12-08 at 10:30."""


# =========================================================================== the rules


@pytest.mark.parametrize("summary", [
    "Not mentioned in this standup", "No update provided.", "N/A", "none", "-", "No specific update was given",
    "The member did not mention this item", "Item was not discussed today", "Didn't talk about it",
])
def test_summaries_saying_the_item_did_not_come_up(summary: str) -> None:
    assert mn.says_not_discussed(summary)


@pytest.mark.parametrize("summary", [
    "", "Finished the API", "No update, still waiting for QA", "No progress, blocked on QA",
    "Nothing left but the code review",
])
def test_real_updates_are_not_mistaken_for_no_update(summary: str) -> None:
    assert not mn.says_not_discussed(summary)


def test_shared_title_words_do_not_count() -> None:
    words = mn.title_keywords(TITLES)
    assert words[11] == {"checkout", "payment", "retry"}  # "Automation" is in most titles: not distinctive
    assert words[15] == frozenset()  # "Item" is generic: only the id can match it
    assert words[16] == {"endpoint", "authentication"}  # "user" is generic
    assert mn.title_keywords({1: "Automation: login", 2: "Automation: refund"}) == {
        1: {"automation", "login"}, 2: {"automation", "refund"}}  # too few items to call a word shared


def test_items_the_notes_refer_to_are_kept_and_the_rest_left_out() -> None:
    matched = [{"id": wid, "summary": "made progress"} for wid in TITLES]
    kept, left_out = mn.check_mentions(matched, TITLES, NOTES)
    # 11 "retries", 12 "reports", 15 "story 15", 16 "Auth" (a shorter form); 13 and 14 never come up.
    assert [m["id"] for m in kept] == [11, 12, 15, 16] and left_out == [13, 14]
    kept, left_out = mn.check_mentions([{"id": 11, "summary": "No update provided"}], TITLES, NOTES)
    assert (kept, left_out) == ([], [11])


def test_ids_count_as_ids_not_as_dates_times_or_versions() -> None:
    text = mn.MeetingText("Worked on 12345 and #77, bug 88, PBI:91; release 1.2026.3 on 2026-12-07 at 10:30")
    assert [text.has_id(i) for i in (12345, 77, 88, 91)] == [True] * 4
    assert [text.has_id(i) for i in (2026, 1030, 3, 7, 12)] == [False] * 5
    assert not mn.MeetingText("2 days left on 5 tasks").has_id(5)  # a short id needs a # or a word like "story"


def test_meeting_text_covers_notes_action_items_and_transcript() -> None:
    text = mn.meeting_text({"notes": "Standup", "action_items": [{"title": "Ship the refund report"}],
                            "transcript": [{"speaker": "Alex", "text": "The retry fix is merged"}]})
    assert text == "Standup\nShip the refund report\nThe retry fix is merged"


# =========================================================================== every path applies them


@pytest.fixture
def titled_board(db_path: Path) -> Path:
    put_snapshot(db_path, MON, [
        wi(101, title="Checkout retry flow", changed=changed_on("2026-12-01")),
        wi(102, title="Refund report export", changed=changed_on("2026-12-01")),
        wi(103, title="Fraud rules engine", changed=changed_on("2026-12-01")),
        wi(201, email=BLAIR, title="Login SSO", changed=changed_on(MON)),
    ])
    return db_path


def test_a_model_that_returns_every_item_only_keeps_the_ones_talked_about(
    titled_board: Path, config_dict: dict[str, Any], secrets: Secrets
) -> None:
    cfg = cfg_cb(config_dict)
    everything = json.dumps({"matched_items": [
        {"id": 101, "summary": "Fixed the retry flow"}, {"id": 102, "summary": "Continuing the export"},
        {"id": 103, "summary": "Not mentioned in this standup"}], "unplanned_work": [], "blockers": [],
        "off_board_ratio": 0.1})
    llm = ScriptedLLM(cfg, {"Alex Alpha": everything})
    notes = "Alex: the retry flow fix is merged. Blair: SSO is waiting on IT."
    summary = run_circleback_ingest(cfg, secrets, titled_board, payloads=[meeting("m-1", MON, notes=notes)],
                                    llm=llm, now=at(MON))
    alex = recs(titled_board)[("m-1", ALEX)]
    assert [m["id"] for m in alex["matched_items"]] == [101]
    assert alex["unmentioned_item_ids"] == [102, 103] and alex["dropped_item_ids"] == []
    assert alex["mention_check"] == mn.MENTION_CHECK_VERSION
    assert summary.unmentioned_item_ids == 2
    # The prompt tells the model to leave out what was not talked about.
    assert "leave out every item they did not talk about" in rc.SYSTEM_PROMPT

    with _app(cfg, titled_board) as client:
        html = client.get("/").text
    assert "Left out, not talked about: #102 Refund report export, #103 Fraud rules engine" in html


def test_extractions_stored_before_the_check_are_checked_at_start_up(
    titled_board: Path, config_dict: dict[str, Any]
) -> None:
    """An upgrade from schema v7: the stored rows are checked once, without the LLM, when the app starts."""
    cfg = cfg_cb(config_dict)
    path = titled_board
    with db.session(path) as conn, db.transaction(conn):
        db.upsert_meeting(conn, {
            "meeting_id": "m-old", "name": "Daily Standup", "started_at": f"{MON}T04:00:00+00:00",
            "meeting_date": MON, "source": "file", "url": None, "remote_updated_at": None, "attendees": [],
            "notes": "Alex: the refund report export is done.", "action_items": [], "transcript": [],
            "content_sha256": "sha-old"}, now=db.utc_now_iso())
        db.save_reconciliation(conn, {
            "meeting_id": "m-old", "member_email": ALEX, "meeting_date": MON, "snapshot_date": MON,
            "match_method": "email", "matched_items": [{"id": i, "summary": "made progress"} for i in (101, 102, 103)],
            "unplanned_work": [], "blockers": [], "off_board_ratio": 0.1, "dropped_item_ids": [],
            "llm_provider": "ollama", "llm_model": "test", "llm_mode": "local", "attempts": 1, "status": "success",
            "error": None, "meeting_sha256": "sha-old"}, now=db.utc_now_iso())
    raw = sqlite3.connect(path)
    assert raw.execute("SELECT mention_check FROM standup_reconciliations").fetchone() == (0,)  # as migrated
    raw.close()

    with _app(cfg, path) as client:
        assert client.get("/health").status_code == 200
    (rec,) = recs(path).values()
    assert [m["id"] for m in rec["matched_items"]] == [102] and rec["unmentioned_item_ids"] == [101, 103]
    assert rec["mention_check"] == mn.MENTION_CHECK_VERSION


def test_migration_8_adds_the_columns_and_keeps_old_rows(tmp_path: Path) -> None:
    path = tmp_path / "v7.db"
    conn = sqlite3.connect(path)
    for statements in db.MIGRATIONS[:7]:
        for statement in statements:
            conn.execute(statement)
    conn.execute("PRAGMA user_version = 7")
    conn.commit()
    conn.close()
    assert db.init_db(path) == db.LATEST_SCHEMA_VERSION >= 8
    with db.session(path) as conn:
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(standup_reconciliations)")}
    assert {"unmentioned_item_ids_json", "mention_check"} <= columns
