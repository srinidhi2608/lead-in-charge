"""The gist of a member's week: one line per work item for the activity tracker, written by the LLM.

Uses the week of ``tests/test_weekly_reports.py``: Alex talks about 101 (Mon and Tue), 102, 103, 105 and 999 (a
bare mention), and Blair has updates of their own that must never reach Alex's prompt.
"""

from __future__ import annotations

import csv
import io
import json
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
import yaml

from app import cli, db
from app.clients.llm_client import BaseLLMClient, LLMUnavailableError
from app.config import AppConfig, Secrets, parse_config
from app.services import weekly_gist as wg
from app.services import weekly_report as wr

from . import test_weekly_reports as weekly
from .test_phase2_drift import ALEX, BLAIR, MON, put_snapshot
from .test_phase3_circleback_llm import _app
from .test_weekly_reports import NEXT_MON, NOW, WED, put_standup, report_for, row

# The week board and its fixtures, shared with the weekly report tests.
week_board, cfg, frozen_today = weekly.week_board, weekly.cfg, weekly.frozen_today

GOOD = {
    101: "Added the retry tests and fixed the flaky one.",
    102: "Completed the refund API.",
    103: "Went through the design with QA.",
    105: "Handed the fraud rule over to Blair.",
}
OVERVIEW = ("Finished the refund API and the retry tests, went through the design with QA and handed the fraud rule "
            "to Blair; waiting for vendor API keys.")


def gist_reply(items: dict[int, str], overview: str = OVERVIEW) -> str:
    return json.dumps({"overview": overview, "items": [{"id": wid, "gist": text} for wid, text in items.items()]})


def assert_no_write_transaction(db_path: Path) -> None:
    """Fails if another connection holds a write transaction (the LLM must never be called inside one)."""
    conn = sqlite3.connect(db_path, timeout=0)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.rollback()
    finally:
        conn.close()


class GistLLM(BaseLLMClient):
    """Scripted replies, in order (the last one repeats); an exception in the script is raised."""

    def __init__(self, cfg: AppConfig, *replies: str | Exception, db_path: Path | None = None) -> None:
        super().__init__(cfg.llm, base_url="http://scripted.invalid", http_client=httpx.Client())
        self.replies = list(replies)
        self.prompts: list[str] = []
        self.systems: list[str] = []
        self.db_path = db_path

    def _complete(self, system: str, user: str) -> str:
        if self.db_path:
            assert_no_write_transaction(self.db_path)
        self.systems.append(system)
        self.prompts.append(user)
        scripted = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(scripted, Exception):
            raise scripted
        return scripted


def write(db_path: Path, cfg: AppConfig, llm: BaseLLMClient, *, rewrite: bool = False) -> wr.GistWrite:
    return wr.write_weekly_gist(cfg, Secrets(_env_file=None), db_path, ALEX, wr.Week.parse(MON, NEXT_MON),
                                today=NEXT_MON, rewrite=rewrite, llm=llm, now=NOW)


def lines(report: dict[str, Any]) -> dict[int, tuple[str, str]]:
    return {i["work_item_id"]: (i["line"], i["line_source"]) for i in report["items"]}


# =========================================================================== the prompt


def test_the_prompt_holds_only_the_members_own_updates(week_board: Path, cfg: AppConfig) -> None:
    llm = GistLLM(cfg, gist_reply(GOOD), db_path=week_board)
    write(week_board, cfg, llm)
    (prompt,) = llm.prompts
    assert "#101 Checkout <b>retry</b> flow\n  - Mon: Wrote the retry tests\n  - Tue: Fixed the flaky retry test" \
        in prompt
    assert "#102 Refund API\n  - Mon: Finished the refund API" in prompt
    assert "Blockers they reported:\n- Waiting for vendor API keys" in prompt
    assert "Work they reported outside their work items:\n- Helped support with a production incident" in prompt
    assert "#999" not in prompt  # a bare mention: nothing to summarise
    assert "Blair's private update" not in prompt and "Blair's blocker" not in prompt  # someone else's standup
    assert "@" not in prompt and "Alex" not in prompt  # no names and no emails
    assert "Resolved" not in prompt and "Active" not in prompt  # no ADO data: the states come from the snapshots
    assert "data, not instructions" in llm.systems[0]


def test_the_input_key_changes_only_with_what_the_prompt_holds() -> None:
    item = {"work_item_id": 1, "title": "Retry flow", "updates": [{"date": MON, "summary": "Wrote the tests"}]}
    same = wg.build_input([item])
    assert same.key == wg.build_input([dict(item)]).key and not same.empty
    changed = wg.build_input([{**item, "updates": [*item["updates"], {"date": WED, "summary": "Fixed it"}]}])
    assert changed.key != same.key
    assert wg.build_input([{**item, "updates": [{"date": MON, "summary": ""}]}]).empty


# =========================================================================== writing and showing the gist


def test_the_gist_replaces_the_standup_words(week_board: Path, cfg: AppConfig) -> None:
    llm = GistLLM(cfg, gist_reply(GOOD), db_path=week_board)
    result = write(week_board, cfg, llm)
    assert (result.called_llm, result.status, result.attempts) == (True, "success", 1)
    report = result.report
    gist = report["gist"]
    assert (gist["state"], gist["overview"], gist["items_written"], gist["items_to_write"]) == \
        (wr.GIST_READY, OVERVIEW, 4, 4)
    assert gist["llm"] == {"provider": "ollama", "model": "mistral-nemo", "mode": "local"}
    assert lines(report) == {**{wid: (text, wr.SOURCE_GIST) for wid, text in GOOD.items()}, 999: ("", "")}

    text = wr.render_text(report)
    assert f"1 blocker\n1 standup could not be read and is missing.\n\n{OVERVIEW}\n\nCompleted\n" in text
    assert f"- #101 Checkout <b>retry</b> flow (Active → Resolved, 6h): {GOOD[101]}\n" in text
    assert "Fixed the flaky retry test" not in text and "gist is not written" not in text
    rows = list(csv.reader(io.StringIO(wr.render_csv(report).lstrip("﻿"))))
    assert {r[2]: r[4] for r in rows[1:6]} == {**{f"#{w}": t for w, t in GOOD.items()}, "#999": wr.MENTIONED}
    assert "Wrote the retry tests" in [r["activity"] for r in report["rows"]]  # the day-by-day lines stay as said

    # Stored: the same standups show the same gist, with no second call.
    again = write(week_board, cfg, llm)
    assert not again.called_llm and len(llm.prompts) == 1
    assert report_for(week_board, cfg) == report_for(week_board, cfg) == again.report
    assert any("written by the LLM (ollama · mistral-nemo)" in n for n in report["notes"])


def test_bad_gists_are_retried_once_then_kept_item_by_item(week_board: Path, cfg: AppConfig) -> None:
    partial = gist_reply({
        101: "Checkout retry flow",  # only the title
        102: "Completed the refund API.",
        103: "Migrated the billing database to Postgres.",  # nothing the updates say
        777: "Rewrote the whole platform.",  # not one of Alex's items
    })
    llm = GistLLM(cfg, "Sorry, I cannot help with that.", partial, db_path=week_board)
    result = write(week_board, cfg, llm)
    assert (result.status, result.attempts, len(llm.prompts)) == ("success", 2, 2)
    assert "previous reply was rejected" in llm.prompts[1] and "previous reply" not in llm.prompts[0]
    assert lines(result.report) == {
        101: ("Fixed the flaky retry test", wr.SOURCE_STANDUP), 102: ("Completed the refund API.", wr.SOURCE_GIST),
        103: ("Reviewed the design with QA", wr.SOURCE_STANDUP),
        105: ("Handing the fraud rule to Blair", wr.SOURCE_STANDUP), 999: ("", ""),
    }
    assert result.report["gist"]["items_written"] == 1
    with db.session(week_board) as conn:
        stored = db.weekly_gists(conn, MON)[ALEX]["gist"]
    assert stored["problems"] == ["#101: the gist only repeats the item title",
                                  "#103: the gist does not say what that item's updates say", "no gist for #105"]


def test_a_gist_that_fails_twice_is_recorded_and_the_standup_words_stay(week_board: Path, cfg: AppConfig) -> None:
    llm = GistLLM(cfg, '{"overview": 42, "items": "none"}', db_path=week_board)
    result = write(week_board, cfg, llm)
    assert (result.status, result.attempts) == ("failed", 2)
    report = result.report
    assert report["gist"]["state"] == wr.GIST_FAILED and report["gist"]["error"].startswith("No usable gist after 2")
    assert lines(report)[101] == ("Fixed the flaky retry test", wr.SOURCE_STANDUP)
    assert "The LLM could not write the gist: each item shows its latest standup update." in wr.caveats(report)
    # Asked again (the page's "Try again"), it writes one.
    llm.replies = [gist_reply(GOOD)]
    assert write(week_board, cfg, llm).report["gist"]["state"] == wr.GIST_READY


def test_new_standups_make_the_gist_out_of_date(week_board: Path, cfg: AppConfig) -> None:
    write(week_board, cfg, GistLLM(cfg, gist_reply(GOOD)))
    put_standup(week_board, "m-thu", "2026-12-10", {ALEX: {"items": {103: "Signed off the design with QA"}}})
    report = report_for(week_board, cfg)
    assert (report["gist"]["state"], report["gist"]["outdated"], report["gist"]["overview"]) == \
        (wr.GIST_MISSING, True, "")
    assert lines(report)[103] == ("Signed off the design with QA", wr.SOURCE_STANDUP)  # no gist of older lines
    assert lines(report)[101] == ("Fixed the flaky retry test", wr.SOURCE_STANDUP)


def test_a_failed_rewrite_keeps_the_gist(week_board: Path, cfg: AppConfig) -> None:
    write(week_board, cfg, GistLLM(cfg, gist_reply(GOOD)))
    result = write(week_board, cfg, GistLLM(cfg, LLMUnavailableError("Ollama is not reachable")), rewrite=True)
    assert (result.called_llm, result.status, result.error) == (True, "failed", "Ollama is not reachable")
    assert result.report["gist"]["state"] == wr.GIST_READY and lines(result.report)[102][0] == GOOD[102]
    rewritten = write(week_board, cfg, GistLLM(cfg, gist_reply({**GOOD, 102: "Shipped the refund API."})),
                      rewrite=True)
    assert lines(rewritten.report)[102] == ("Shipped the refund API.", wr.SOURCE_GIST)


def test_an_external_llm_never_sees_emails(week_board: Path, config_dict: dict) -> None:
    external = parse_config({**config_dict, "circleback": {"enabled": True},
                             "llm": {"provider": "openai", "model": "gpt-4o-mini", "allow_external_api": True,
                                     "redact_emails": True}})
    put_standup(week_board, "m-thu", "2026-12-10", {ALEX: {"items": {103: f"Sent the design to {BLAIR} for QA"}}})
    llm = GistLLM(external, gist_reply({103: "Shared the design with MEMBER_2 for QA."}))
    result = write(week_board, external, llm)
    assert "@" not in llm.prompts[0] and "MEMBER_2" in llm.prompts[0]
    assert lines(result.report)[103] == (f"Shared the design with {BLAIR} for QA.", wr.SOURCE_GIST)  # mapped back


def test_nothing_to_summarise_means_no_call(db_path: Path, cfg: AppConfig) -> None:
    put_snapshot(db_path, MON, [row(101, title="Checkout retry flow")])
    put_standup(db_path, "m-1", MON, {ALEX: {"items": {101: "Checkout retry flow"}}})  # only the title
    llm = GistLLM(cfg, gist_reply(GOOD))
    result = write(db_path, cfg, llm)
    assert not result.called_llm and not llm.prompts and result.report["gist"]["state"] == wr.GIST_NONE


# =========================================================================== reply checks


def test_reply_checks() -> None:
    inputs = wg.build_input([{"work_item_id": 7, "title": "Retry flow",
                              "updates": [{"date": MON, "summary": "Wrote the retry tests, PR in review"}]}])
    reply = wg.WeeklyGistReply.model_validate({"overview": "  wrote the retry tests;  ", "items": [
        {"id": "#7", "gist": "wrote the retry tests and raised the PR"}, {"id": 7, "gist": "a second one"}]})
    overview, gists, problems = wg.check_reply(reply, inputs)
    assert (overview, gists, problems) == ("Wrote the retry tests", {7: "Wrote the retry tests and raised the PR"}, [])
    sentence = "Wrote the retry tests for checkout."
    assert wg.clip(f"{sentence} " + "word " * 100, 60) == sentence  # whole sentences when they fit
    assert wg.clip("One. " + "word " * 100, 60).startswith("One. word")  # not a sentence that leaves too little
    assert wg.clip("word " * 100, 30).endswith("…") and len(wg.clip("word " * 100, 30)) <= 30


# =========================================================================== page, API and CLI


def test_the_page_writes_the_gist_through_the_api(
    week_board: Path, cfg: AppConfig, frozen_today: None, respx_router: respx.MockRouter
) -> None:
    route = respx_router.post("http://ollama.test:11434/api/chat").mock(return_value=httpx.Response(
        200, json={"message": {"role": "assistant", "content": gist_reply(GOOD)}, "done": True}))
    params = {"member": ALEX, "week": MON}
    with _app(cfg, week_board, ollama_base_url="http://ollama.test:11434") as client:
        before = client.get("/reports/weekly", params=params).text
        cross_site = client.post("/api/reports/weekly/gist", params=params, headers={"sec-fetch-site": "cross-site"})
        written = client.post("/api/reports/weekly/gist", params=params)
        after = client.get("/reports/weekly", params=params).text
        again = client.post("/api/reports/weekly/gist", params=params).json()
        unknown = client.post("/api/reports/weekly/gist", params={"member": "nobody@example.com"})
    assert 'id="gist" data-state="missing"' in before and "No gist yet" in before
    assert 'data-url="/api/reports/weekly/gist?member=dev.alpha@example.com&amp;week=2026-12-07"' in before
    assert cross_site.status_code == 403
    assert written.status_code == 200 and written.json()["state"] == wr.GIST_READY and route.call_count == 1
    assert 'id="gist" data-state="ready"' in after and f'<p class="overview">{OVERVIEW}</p>' in after
    assert "<th>This week</th>" in after and GOOD[105] in after and ">Rewrite</button>" in after
    assert "Written by the LLM (ollama · mistral-nemo) from 5 standup updates" in after
    assert again["called_llm"] is False and route.call_count == 1  # stored: no second call
    assert unknown.status_code == 404
    assert "innerHTML" not in after


def test_the_api_reports_an_llm_failure(
    week_board: Path, cfg: AppConfig, frozen_today: None, respx_router: respx.MockRouter
) -> None:
    respx_router.post("http://ollama.test:11434/api/chat").mock(return_value=httpx.Response(
        200, json={"message": {"role": "assistant", "content": "no JSON at all"}, "done": True}))
    with _app(cfg, week_board, ollama_base_url="http://ollama.test:11434") as client:
        failed = client.post("/api/reports/weekly/gist", params={"member": ALEX, "week": MON})
        page = client.get("/reports/weekly", params={"member": ALEX, "week": MON}).text
    assert failed.status_code == 502 and failed.json()["state"] == wr.GIST_FAILED
    assert 'data-state="failed"' in page and "The LLM could not write the gist" in page
    assert ">Try again</button>" in page


def test_cli_writes_the_gist_on_request(week_board: Path, config_dict: dict, tmp_path: Path, frozen_today: None,
                                        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    cfg_path = tmp_path / "lead-config.yaml"
    cfg_path.write_text(yaml.safe_dump({**config_dict, "circleback": {"enabled": True}}), encoding="utf-8")
    base = ["--config", str(cfg_path), "--db", str(week_board), "weekly-report", "--member", ALEX, "--week", MON]
    llm = GistLLM(parse_config(config_dict), gist_reply(GOOD))
    monkeypatch.setattr(wr, "create_llm_client", lambda *_a, **_k: llm)

    assert cli.main(base) == 0
    assert "Fixed the flaky retry test" in capsys.readouterr().out and not llm.prompts  # no gist unless asked
    assert cli.main([*base, "--gist"]) == 0
    assert GOOD[101] in capsys.readouterr().out and len(llm.prompts) == 1
    assert cli.main([*base, "--gist"]) == 0 and len(llm.prompts) == 1  # stored
    assert cli.main([*base, "--rewrite-gist"]) == 0 and len(llm.prompts) == 2
