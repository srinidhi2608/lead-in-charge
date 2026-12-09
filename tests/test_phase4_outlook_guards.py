"""Phase 4: the transparent Outlook notifier, the dual-lock send policy and the scheduler.

Microsoft Graph and the identity platform are mocked with respx; ``/sendMail`` call counts prove
that mail is sent only when every lock holds. Clocks are injected, so leave windows are exact.
"""

from __future__ import annotations

import copy
import json
import re
import sqlite3
from datetime import date, datetime, timedelta, tzinfo
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx
import yaml

from app import cli, db
from app.clients.graph_client import (
    AUTOMATED_DISCLOSURE,
    SUBJECT_PREFIX,
    GraphAuthError,
    GraphClient,
    OutgoingMessage,
    SendBlockedError,
    SendPermit,
    create_graph_client,
    issue_send_permit,
)
from app.config import AppConfig, ConfigError, Secrets, parse_config
from app.services import notifier as nt
from app.services.delta_engine import evaluate_drift
from app.services.notifier import NotEvaluatedError, run_notifier, select_alerts
from app.services.scheduler import build_scheduler, describe_schedule

from .conftest import TEST_PAT, FakeAdo
from .test_phase2_drift import ALEX, BLAIR, MON, changed_on, put_snapshot, wi
from .test_phase3_circleback_llm import _app, at

GRAPH = "https://graph.microsoft.com/v1.0"
TOKEN_URL = "https://login.microsoftonline.com/tenant-test/oauth2/v2.0/token"
CLIENT_SECRET = "graph-secret-SENTINEL-55"
ACCESS_TOKEN = "graph-token-SENTINEL-66"
DELEGATED_TOKEN = "delegated-token-SENTINEL-77"
BACKUP = "acting.backup@example.com"
SENDER = "dge-checkins@example.com"
TUE, WED, THU = "2026-12-08", "2026-12-09", "2026-12-10"
NOW = at(MON, "10:00")  # Monday 10:00 in the lead's time zone (IST)
WINDOWS = {
    "unset": (None, None),
    "before": (TUE, WED),
    "inside": (MON, WED),
    "after": ("2026-11-30", "2026-12-04"),
}
FIRST_PERSON = re.compile(r"\b(I|I'm|I've|I'll|me|my|mine|myself)\b")


# =========================================================================== helpers


def graph_secrets(**extra: Any) -> Secrets:
    return Secrets(_env_file=None, ado_pat=TEST_PAT, graph_tenant_id="tenant-test", graph_client_id="client-test",
                   graph_client_secret=CLIENT_SECRET, **extra)


def cfg_n(
    config_dict: dict[str, Any],
    *,
    enabled: bool = False,
    auto_send: bool = False,
    window: str = "unset",
    backup: str | None = BACKUP,
    graph: bool = True,
    notifier: dict[str, Any] | None = None,
    **sections: Any,
) -> AppConfig:
    data = copy.deepcopy(config_dict)
    start, end = WINDOWS[window]
    data["lead_governance"] = {
        "leave_mode": {"enabled": enabled, "auto_send_outlook": auto_send, "start_date": start, "end_date": end,
                       "acting_backup_email": backup},
        "notifier": notifier or {},
    }
    data["graph"] = {"enabled": graph, "sender_mailbox": SENDER}
    data.update(sections)
    return parse_config(data)


def with_leave(cfg: AppConfig, **changes: Any) -> AppConfig:
    """Change leave mode *without* the config validators, to prove the runtime checks stand alone."""
    leave = cfg.lead_governance.leave_mode.model_copy(update=changes)
    governance = cfg.lead_governance.model_copy(update={"leave_mode": leave})
    return cfg.model_copy(update={"lead_governance": governance})


def client_for(cfg: AppConfig, secrets: Secrets | None = None, *, now: Any = NOW) -> GraphClient | None:
    return create_graph_client(cfg, secrets or graph_secrets(), http_client=httpx.Client(), sleep=lambda _s: None,
                               now=lambda: now)


def notify(cfg: AppConfig, db_path: Path, *, secrets: Secrets | None = None, now: Any = NOW,
           **kwargs: Any) -> nt.NotifySummary:
    secrets = secrets or graph_secrets()
    return run_notifier(cfg, secrets, db_path, graph=client_for(cfg, secrets, now=now), now=now, **kwargs)


def audit(db_path: Path, **filters: Any) -> list[dict[str, Any]]:
    with db.session(db_path) as conn:
        return list(reversed(db.list_notifications(conn, **filters)))


def by_recipient(db_path: Path, kind: str = "member_checkin") -> dict[str, list[dict[str, Any]]]:
    rows: dict[str, list[dict[str, Any]]] = {}
    for row in audit(db_path):
        if row["notification_type"] == kind:
            rows.setdefault(row["recipient_email"], []).append(row)
    return rows


@pytest.fixture
def board(db_path: Path, config_dict: dict[str, Any]) -> Path:
    """An evaluated Monday snapshot: Alex has a stall and a deadline risk, Blair a long stall,
    plus one unassigned stalled item that must never produce a check-in."""
    put_snapshot(db_path, MON, [
        wi(101, changed=changed_on("2026-12-01"), title="Checkout <b>retry</b> flow"),
        wi(102, changed=changed_on(MON), target=TUE),
        wi(201, email=BLAIR, changed=changed_on("2026-11-24")),
        wi(301, email=None, changed=changed_on("2026-12-01")),
    ])
    evaluate_drift(parse_config(config_dict), db_path, now=NOW)
    return db_path


@pytest.fixture
def graph_api(respx_router: respx.MockRouter) -> SimpleNamespace:
    counter = {"n": 0}

    def draft(_request: httpx.Request) -> httpx.Response:
        counter["n"] += 1
        return httpx.Response(201, json={"id": f"draft-{counter['n']}"})

    mailbox = rf"{re.escape(GRAPH)}/(users/[^/]+|me)"
    return SimpleNamespace(
        token=respx_router.post(TOKEN_URL).mock(
            return_value=httpx.Response(200, json={"access_token": ACCESS_TOKEN, "expires_in": 3600})),
        drafts=respx_router.post(url__regex=mailbox + "/messages$").mock(side_effect=draft),
        send=respx_router.post(url__regex=mailbox + "/sendMail$").mock(return_value=httpx.Response(202)),
    )


def message(to: str = ALEX, **overrides: Any) -> OutgoingMessage:
    fields = {"to": to, "subject": f"{SUBJECT_PREFIX} 1 item to review", "cc": (BACKUP,),
              "body": f"Hello,\n\n{AUTOMATED_DISCLOSURE} Test Lead is out of office."}
    fields.update(overrides)
    return OutgoingMessage(**fields)


# =========================================================================== the dual lock


@pytest.mark.parametrize("window", list(WINDOWS))
@pytest.mark.parametrize("auto_send", [False, True])
@pytest.mark.parametrize("enabled", [False, True])
def test_send_mail_is_called_only_when_all_three_locks_hold(
    board: Path, config_dict: dict, graph_api: SimpleNamespace, enabled: bool, auto_send: bool, window: str
) -> None:
    start, end = WINDOWS[window]
    cfg = with_leave(
        cfg_n(config_dict), enabled=enabled, auto_send_outlook=auto_send,
        start_date=date.fromisoformat(start) if start else None,
        end_date=date.fromisoformat(end) if end else None,
    )
    summary = notify(cfg, board)
    all_locks = enabled and auto_send and window == "inside"
    assert graph_api.send.call_count == (2 if all_locks else 0)  # Alex and Blair; never the unassigned item
    assert graph_api.drafts.call_count == (2 if enabled and not all_locks else 0)
    expected = "sent" if all_locks else ("drafted" if enabled else "dry_run")
    assert {r["recipient_email"]: r["status"] for r in audit(board, status=expected)} == {ALEX: expected,
                                                                                          BLAIR: expected}
    assert summary.mode == ("leave_send" if all_locks else ("leave_draft" if enabled else "calibration"))


def test_calibration_never_emails_members_and_saves_the_digest_once(
    board: Path, config_dict: dict, graph_api: SimpleNamespace
) -> None:
    cfg = cfg_n(config_dict)
    first = notify(cfg, board)
    second = notify(cfg, board)
    assert (first.mode, first.delivery, first.digest_saved) == ("calibration", "dry_run", True)
    assert not graph_api.token.called and not graph_api.drafts.called and not graph_api.send.called
    digests = [r for r in audit(board) if r["notification_type"] == "lead_digest"]
    assert len(digests) == 1 and digests[0]["status"] == "saved" and digests[0]["recipient_email"] == "lead@example.com"
    assert "Daily Lead Calibration Digest" in digests[0]["body"] or digests[0]["body"].startswith("#")
    previews = by_recipient(board)
    assert set(previews) == {ALEX, BLAIR} and all(r["status"] == "dry_run" for rows in previews.values() for r in rows)
    assert second.digest_saved and second.dry_run == 2

    quiet = cfg_n(config_dict, notifier={"calibration_previews": False})
    summary = notify(quiet, board)
    assert summary.delivery == "none" and summary.members == 0
    assert not graph_api.drafts.called and not graph_api.send.called


def test_every_check_in_is_transparent_and_never_written_as_the_lead(
    board: Path, config_dict: dict, graph_api: SimpleNamespace
) -> None:
    cfg = cfg_n(config_dict, enabled=True, auto_send=True, window="inside", notifier={"cc_lead": True})
    summary = notify(cfg, board)
    assert summary.sent == 2 and summary.status == "success"
    bodies = {json.loads(c.request.content)["message"]["toRecipients"][0]["emailAddress"]["address"]:
              json.loads(c.request.content) for c in graph_api.send.calls}
    payload = bodies[ALEX]
    msg = payload["message"]
    assert msg["subject"].startswith(SUBJECT_PREFIX) and msg["subject"].endswith(f"items to review ({MON})")
    assert msg["body"]["contentType"] == "Text"
    text = msg["body"]["content"]
    assert AUTOMATED_DISCLOSURE in text and "Test Lead is out of office from 2026-12-07 to 2026-12-09" in text
    assert {r["emailAddress"]["address"] for r in msg["ccRecipients"]} == {BACKUP, "lead@example.com"}
    assert [r["emailAddress"]["address"] for r in msg["replyTo"]] == [BACKUP]
    assert msg["internetMessageHeaders"] == [{"name": "X-Delivery-Governance", "value": "automated-check-in"}]
    assert payload["saveToSentItems"] is True
    assert "#101 Checkout <b>retry</b> flow" in text and "_workitems/edit/101" in text
    assert "#301" not in text and "#201" not in text  # unassigned work and other members' items stay out
    for body in bodies.values():
        assert not FIRST_PERSON.search(body["message"]["body"]["content"]), body["message"]["body"]["content"]
    assert graph_api.token.call_count == 1  # one cached app-only token for the whole run


def test_the_subject_prefix_and_disclosure_cannot_be_configured_or_skipped(
    config_dict: dict, respx_router: respx.MockRouter
) -> None:
    with pytest.raises(ConfigError, match="subject_prefix"):
        cfg_n(config_dict, notifier={"subject_prefix": "[Hi]"})
    cfg = cfg_n(config_dict, enabled=True, window="inside")
    client = client_for(cfg)
    assert client is not None
    with pytest.raises(SendBlockedError, match="subject"):
        client.create_draft(message(subject="Quick question"))
    with pytest.raises(SendBlockedError, match="disclosure"):
        client.create_draft(message(body="Hello, please update the board."))
    with pytest.raises(SendBlockedError, match="acting_backup_email"):
        client.create_draft(message(cc=()))
    assert not respx_router.calls  # refused before any HTTP request


# =========================================================================== permits


def test_send_mail_requires_a_permit_and_re_checks_every_lock(
    config_dict: dict, graph_api: SimpleNamespace
) -> None:
    sending = cfg_n(config_dict, enabled=True, auto_send=True, window="inside")
    leave = sending.lead_governance.leave_mode
    client = client_for(sending)
    assert client is not None
    today = NOW.date()

    with pytest.raises(SendBlockedError):
        client.send_mail(message(), None)  # type: ignore[arg-type]
    with pytest.raises(SendBlockedError, match="issue_send_permit"):
        SendPermit(object(), recipient=ALEX, day=today, backup=BACKUP)
    permit = issue_send_permit(leave, today, ALEX)
    with pytest.raises(AttributeError):
        permit.recipient = BLAIR  # type: ignore[misc]
    with pytest.raises(SendBlockedError, match="different recipient"):
        client.send_mail(message(to=BLAIR), permit)
    with pytest.raises(SendBlockedError, match="outside the leave window"):
        issue_send_permit(leave, today + timedelta(days=5), ALEX)
    for locks_off in ({"enabled": False}, {"auto_send_outlook": False}):
        with pytest.raises(SendBlockedError):
            issue_send_permit(with_leave(sending, **locks_off).lead_governance.leave_mode, today, ALEX)

    # A valid permit is useless to a client whose own settings or clock say no.
    drafts_only = client_for(with_leave(sending, auto_send_outlook=False))
    tomorrow = client_for(sending, now=NOW + timedelta(days=1))
    after_window = client_for(sending, now=NOW + timedelta(days=5))
    with pytest.raises(SendBlockedError, match="auto_send_outlook"):
        drafts_only.send_mail(message(), permit)  # type: ignore[union-attr]
    with pytest.raises(SendBlockedError, match="issued for"):
        tomorrow.send_mail(message(), permit)  # type: ignore[union-attr]
    with pytest.raises(SendBlockedError, match="outside the leave window"):
        after_window.send_mail(message(), permit)  # type: ignore[union-attr]
    assert graph_api.send.call_count == 0

    client.send_mail(message(), permit)
    assert graph_api.send.call_count == 1


# =========================================================================== cooldowns


@pytest.mark.parametrize("hours_ago, expected", [(47, "skipped_cooldown"), (49, "sent")])
def test_send_cooldown_boundaries(
    board: Path, config_dict: dict, graph_api: SimpleNamespace, hours_ago: int, expected: str
) -> None:
    with db.session(board) as conn, db.transaction(conn):
        db.insert_notification(conn, {
            "created_at": (NOW - timedelta(hours=hours_ago)).isoformat(), "notification_type": "member_checkin",
            "mode": "leave_send", "recipient_email": ALEX, "cc": [BACKUP], "subject": SUBJECT_PREFIX, "body": "x",
            "status": "sent", "alert_ids": [],
        })
    cfg = cfg_n(config_dict, enabled=True, auto_send=True, window="inside")
    notify(cfg, board)
    latest = {email: rows[-1] for email, rows in by_recipient(board).items()}
    assert latest[ALEX]["status"] == expected and latest[BLAIR]["status"] == "sent"
    assert graph_api.send.call_count == (1 if expected == "skipped_cooldown" else 2)
    if expected == "skipped_cooldown":
        assert "cooldown is 48h" in latest[ALEX]["reason"]


def test_drafts_have_their_own_cooldown(board: Path, config_dict: dict, graph_api: SimpleNamespace) -> None:
    cfg = cfg_n(config_dict, enabled=True, window="before", notifier={"draft_cooldown_hours": 24})
    first = notify(cfg, board)
    again = notify(cfg, board, now=NOW + timedelta(hours=2))
    next_day = notify(cfg, board, now=NOW + timedelta(hours=25))
    assert (first.drafted, again.skipped_cooldown, next_day.drafted) == (2, 2, 2)
    assert graph_api.drafts.call_count == 4 and graph_api.send.call_count == 0
    assert audit(board, status="drafted")[0]["graph_message_id"] == "draft-1"


# =========================================================================== dry runs and failures


@pytest.mark.parametrize("secrets_kw, graph_enabled", [({}, True), (None, False)])
def test_without_outlook_every_check_in_is_a_dry_run(
    board: Path, config_dict: dict, respx_router: respx.MockRouter, secrets_kw: dict | None, graph_enabled: bool
) -> None:
    cfg = cfg_n(config_dict, enabled=True, auto_send=True, window="inside", graph=graph_enabled)
    secrets = Secrets(_env_file=None) if secrets_kw is not None else graph_secrets()
    summary = run_notifier(cfg, secrets, board, now=NOW)
    assert (summary.mode, summary.delivery, summary.dry_run, summary.sent) == ("leave_send", "dry_run", 2, 0)
    assert summary.dry_run_reason.startswith("Outlook unavailable")
    assert not respx_router.calls


def test_explicit_dry_run_never_calls_graph(board: Path, config_dict: dict, graph_api: SimpleNamespace) -> None:
    cfg = cfg_n(config_dict, enabled=True, auto_send=True, window="inside")
    summary = notify(cfg, board, dry_run=True)
    assert (summary.delivery, summary.dry_run, summary.digest_saved) == ("dry_run", 2, False)
    assert not graph_api.token.called and not graph_api.send.called and not graph_api.drafts.called
    assert {r["mode"] for r in audit(board)} == {"dry_run"}


def test_stale_ado_data_never_produces_drafts_or_sends(
    board: Path, config_dict: dict, graph_api: SimpleNamespace
) -> None:
    cfg = with_leave(cfg_n(config_dict, enabled=True, auto_send=True, window="inside"),
                     end_date=date(2026, 12, 11))
    summary = notify(cfg, board, now=at(THU))
    assert summary.blocked == 2 and summary.sent == 0 and not graph_api.send.called
    assert "max_snapshot_age_days" in audit(board, status="blocked")[0]["reason"]


def test_graph_auth_failure_stops_further_attempts(
    board: Path, config_dict: dict, graph_api: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    graph_api.send.mock(return_value=httpx.Response(403, json={"error": {"code": "ErrorAccessDenied",
                                                                         "message": "Access is denied."}}))
    cfg = cfg_n(config_dict, enabled=True, auto_send=True, window="inside")
    summary = notify(cfg, board)
    assert (summary.status, summary.failed, graph_api.send.call_count) == ("failed", 2, 1)
    reasons = [r["reason"] for r in audit(board, status="failed")]
    assert "ErrorAccessDenied" in reasons[0] and reasons[1].startswith("not attempted")
    assert ACCESS_TOKEN not in caplog.text and CLIENT_SECRET not in caplog.text


def test_a_transient_graph_error_fails_one_check_in_only(
    board: Path, config_dict: dict, graph_api: SimpleNamespace
) -> None:
    graph_api.drafts.side_effect = [httpx.Response(500)] * 3 + [httpx.Response(201, json={"id": "draft-ok"})]
    cfg = cfg_n(config_dict, enabled=True, window="inside")
    summary = notify(cfg, board)
    assert (summary.failed, summary.drafted, summary.status) == (1, 1, "failed")


def test_token_errors_never_echo_the_client_secret(config_dict: dict, respx_router: respx.MockRouter) -> None:
    respx_router.post(TOKEN_URL).mock(return_value=httpx.Response(401, json={
        "error": "invalid_client", "error_description": "AADSTS7000215: Invalid client secret provided.\nTrace"}))
    client = client_for(cfg_n(config_dict, enabled=True, window="inside"))
    with pytest.raises(GraphAuthError) as exc:
        client.create_draft(message())  # type: ignore[union-attr]
    assert "invalid_client" in str(exc.value) and CLIENT_SECRET not in str(exc.value)
    form = respx_router.calls[0].request.content.decode()
    assert "grant_type=client_credentials" in form and "scope=https%3A%2F%2Fgraph.microsoft.com%2F.default" in form


def test_delegated_token_writes_to_me(config_dict: dict, graph_api: SimpleNamespace) -> None:
    cfg = cfg_n(config_dict, enabled=True, window="inside")
    client = client_for(cfg, Secrets(_env_file=None, graph_access_token=DELEGATED_TOKEN))
    assert client is not None and client.describe() == {"auth_mode": "delegated", "mailbox": "me"}
    assert client.create_draft(message()) == "draft-1"
    request = graph_api.drafts.calls[0].request
    assert request.url.path == "/v1.0/me/messages" and request.headers["Authorization"] == f"Bearer {DELEGATED_TOKEN}"
    assert not graph_api.token.called


# =========================================================================== selection and content


def test_alert_selection_skips_unassigned_excluded_the_lead_and_filtered_alerts(config_dict: dict) -> None:
    def alert(i: int, email: str | None, kind: str = "stall", severity: str = "medium") -> dict[str, Any]:
        return {"id": i, "alert_type": kind, "severity": severity, "member_email": email, "work_item_id": i,
                "summary": "s", "details": {}}

    alerts = [alert(1, ALEX), alert(2, None), alert(3, "build.bot@example.com"), alert(4, "lead@example.com"),
              alert(5, BLAIR, "focus_deviation", "high"), alert(6, BLAIR, "stall", "low")]
    assert {k: [a["id"] for a in v] for k, v in select_alerts(cfg_n(config_dict), alerts).items()} == {
        ALEX: [1], BLAIR: [5]}
    strict = cfg_n(config_dict, notifier={"min_severity": "high", "alert_types": ["focus_deviation"]})
    assert list(select_alerts(strict, alerts)) == [BLAIR]


def test_long_check_ins_are_capped(board: Path, config_dict: dict) -> None:
    cfg = cfg_n(config_dict, notifier={"max_items_per_message": 1, "include_work_item_links": False})
    notify(cfg, board)
    body = by_recipient(board)[ALEX][0]["body"]
    assert "... and 1 more item on the board." in body and "_workitems" not in body
    assert by_recipient(board)[ALEX][0]["subject"] == f"{SUBJECT_PREFIX} 2 items to review ({MON})"


def test_the_notifier_needs_a_fresh_evaluation(db_path: Path, config_dict: dict) -> None:
    cfg = cfg_n(config_dict)
    with pytest.raises(NotEvaluatedError, match="No ADO snapshot"):
        run_notifier(cfg, graph_secrets(), db_path, now=NOW)
    put_snapshot(db_path, MON, [wi(101)])
    with pytest.raises(NotEvaluatedError, match="not been evaluated"):
        run_notifier(cfg, graph_secrets(), db_path, now=NOW)
    evaluate_drift(cfg, db_path, now=NOW)
    put_snapshot(db_path, MON, [wi(101)])  # re-synced after the evaluation
    with pytest.raises(NotEvaluatedError, match="re-synced"):
        run_notifier(cfg, graph_secrets(), db_path, now=NOW)


# =========================================================================== scheduler


def test_scheduler_registers_jobs_only_when_enabled(config_dict: dict) -> None:
    assert build_scheduler(cfg_n(config_dict), Secrets(_env_file=None), "x.db") is None
    with pytest.raises(ConfigError, match="weekday names"):
        cfg_n(config_dict, schedule={"enabled": True, "notifier_cron": "0 9 * * 1-5"})
    cfg = cfg_n(config_dict, schedule={"enabled": True, "circleback_ingest_cron": None})
    scheduler = build_scheduler(cfg, Secrets(_env_file=None), "x.db")
    assert scheduler is not None
    assert [j.id for j in scheduler.get_jobs()] == ["ado_sync", "drift_eval", "notifier"]
    assert all(str(j.trigger.timezone) == "Asia/Kolkata" for j in scheduler.get_jobs())
    scheduler.start(paused=True)
    try:
        info = describe_schedule(cfg, scheduler)
        assert [j["id"] for j in info["jobs"]] == ["ado_sync", "drift_eval", "notifier"]
        assert all(j["next_run"] and j["next_run"].endswith("+05:30") for j in info["jobs"])
        assert info["jobs"][2]["next_run"][11:16] == "09:00"
    finally:
        scheduler.shutdown(wait=False)


def test_app_starts_and_stops_the_scheduler(board: Path, config_dict: dict) -> None:
    cfg = cfg_n(config_dict, schedule={"enabled": True})
    with _app(cfg, board) as client:
        health = client.get("/health").json()
        scheduler = client.app.state.ctx.scheduler
        assert health["scheduler"] == {"enabled": True, "running": True} and scheduler.running
        assert health["governance_mode"] == "calibration"
    assert not scheduler.running
    with _app(cfg_n(config_dict), board) as client:
        assert client.get("/health").json()["scheduler"] == {"enabled": False, "running": False}


# =========================================================================== API, dashboard and CLI


def test_api_and_notifications_tab(board: Path, config_dict: dict, respx_router: respx.MockRouter) -> None:
    cfg = cfg_n(config_dict, enabled=True, auto_send=True, window="inside")
    with _app(cfg, board, **graph_secrets().model_dump()) as client:
        res = client.post("/api/notify/run?dry_run=true")
        assert res.status_code == 200, res.text
        assert (res.json()["delivery"], res.json()["dry_run"]) == ("dry_run", 2)
        rows = client.get("/api/notifications").json()["notifications"]
        assert {r["recipient_email"] for r in rows} == {ALEX, BLAIR} and all(r["cc"] == [BACKUP] for r in rows)
        gov = client.get("/api/governance").json()
        assert gov["mode"]["key"] == "leave_send" and gov["mode"]["send_allowed"] is True
        assert gov["graph"] == {"enabled": True, "usable": True, "auth_mode": "app", "mailbox": SENDER,
                                "reason": None}
        html = client.get("/").text
        everything = html + json.dumps(gov) + json.dumps(rows) + client.get("/health").text
    assert not respx_router.calls
    assert 'id="panel-notifications"' in html and "Automatic sending is ON" in html
    assert "Checkout &lt;b&gt;retry&lt;/b&gt; flow" in html and "Checkout <b>retry</b>" not in html
    for secret in (CLIENT_SECRET, ACCESS_TOKEN, TEST_PAT):
        assert secret not in everything


class _MondayClock(datetime):
    """``datetime`` whose ``now()`` is the test's Monday: the routes read the clock themselves."""

    @classmethod
    def now(cls, tz: tzinfo | None = None) -> datetime:  # type: ignore[override]
        return NOW.astimezone(tz) if tz else NOW


def test_api_notify_errors(db_path: Path, board: Path, config_dict: dict, graph_api: SimpleNamespace,
                           tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import app.main

    monkeypatch.setattr(nt, "datetime", _MondayClock)  # leave window and snapshot age as on Monday
    monkeypatch.setattr(app.main, "_today", lambda cfg: date.fromisoformat(MON))
    empty = tmp_path / "empty.db"
    db.init_db(empty)
    with _app(cfg_n(config_dict), empty) as client:
        assert client.post("/api/notify/run").status_code == 409
    graph_api.drafts.mock(return_value=httpx.Response(403, json={"error": {"code": "ErrorAccessDenied"}}))
    cfg = cfg_n(config_dict, enabled=True, window="inside")
    with _app(cfg, board, **graph_secrets().model_dump()) as client:
        res = client.post("/api/notify/run")
    assert res.status_code == 502 and res.json()["summary"]["failed"] == 2


def test_trigger_routes_refuse_cross_site_browser_requests(board: Path, config_dict: dict) -> None:
    with _app(cfg_n(config_dict), board) as client:
        evil = client.post("/api/notify/run?dry_run=true", headers={"Origin": "https://evil.example"})
        fetch = client.post("/api/sync/ado", headers={"Sec-Fetch-Site": "cross-site"})
        same_site = client.post("/api/notify/run?dry_run=true", headers={"Origin": "http://testserver"})
        no_origin = client.post("/api/notify/run?dry_run=true")  # curl / CLI
        webhook = client.post("/api/webhooks/circleback", headers={"Origin": "https://evil.example"})
        reads = client.get("/api/notifications", headers={"Origin": "https://evil.example"})
    assert (evil.status_code, fetch.status_code) == (403, 403)
    assert (same_site.status_code, no_origin.status_code, reads.status_code) == (200, 200, 200)
    assert webhook.status_code == 404  # exempt from this check; it has its own HMAC signature check


def test_cli_notify_and_run_daily(
    fake_ado: FakeAdo, config_dict: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    cfg_path = tmp_path / "lead-config.yaml"
    cfg_path.write_text(yaml.safe_dump(config_dict), encoding="utf-8")
    db_file = tmp_path / "cli.db"
    base = ["--config", str(cfg_path), "--db", str(db_file)]

    assert cli.main([*base, "notify", "--dry-run"]) == 2
    assert "No ADO snapshot" in capsys.readouterr().err

    monkeypatch.setenv("ADO_PAT", TEST_PAT)
    assert cli.main([*base, "run-daily", "--dry-run"]) == 0
    out = json.loads(capsys.readouterr().out)
    steps = out["steps"]
    assert [steps[s]["status"] for s in ("ado_sync", "circleback_ingest", "drift_eval", "notifier")] == [
        "success", "skipped", "success", "success"]
    assert steps["notifier"]["delivery"] == "dry_run"

    assert cli.main([*base, "notify"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["mode"] == "calibration" and summary["digest_saved"] is True

    assert cli.main([*base, "check-config"]) == 0
    text = capsys.readouterr().out
    assert "Notifier:   calibration" in text and "Outlook:    dry run only" in text and "Schedule:   off" in text


def test_migration_v4_to_v5_adds_the_audit(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as conn:
        for version, statements in enumerate(db.MIGRATIONS[:4], start=1):
            for statement in statements:
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {version}")
    assert db.init_db(path) == db.LATEST_SCHEMA_VERSION >= 5
    bad = {"created_at": "x", "notification_type": "member_checkin", "mode": "leave_send", "recipient_email": ALEX,
           "subject": "s", "body": "b", "status": "emailed"}
    with db.session(path) as conn, pytest.raises(sqlite3.IntegrityError):
        db.insert_notification(conn, bad)
