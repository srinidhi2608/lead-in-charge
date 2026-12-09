"""Phase 3: Circleback ingestion, the pluggable LLM client and standup ↔ board reconciliation.

All HTTP is mocked with respx (Circleback, Ollama and every online provider); pipeline tests use a
scripted in-process LLM so they exercise validation, retries and the deterministic cross-checks.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx
import yaml
from fastapi.testclient import TestClient

from app import cli, db
from app.clients.circleback_client import (
    CirclebackApiError,
    CirclebackAuthError,
    CirclebackClient,
    CirclebackConfigurationError,
    CirclebackPayloadError,
    parse_meeting,
    verify_signature,
)
from app.clients.llm_client import (
    AnthropicClient,
    BaseLLMClient,
    EmailRedactor,
    ExternalLLMNotAllowedError,
    LLMConfigurationError,
    LLMResponseError,
    LLMUnavailableError,
    create_llm_client,
    extract_json_object,
)
from app.config import AppConfig, ConfigError, LLMConfig, Secrets, parse_config
from app.main import create_app
from app.services import delta_engine as de
from app.services import reconciler as rc
from app.services import standup_ingest
from app.services.delta_engine import evaluate_drift, render_markdown
from app.services.standup_ingest import CirclebackDisabledError, run_circleback_ingest

from .test_phase2_drift import ALEX, BLAIR, MON, changed_on, put_snapshot, wi

TUE, WED = "2026-12-08", "2026-12-09"
IST = ZoneInfo("Asia/Kolkata")
CB = "https://circleback.ai/api"
WEBHOOK_SECRET = "whsec-test-SENTINEL-77"
API_KEY = "cb_test-SENTINEL-91"
OPENAI_KEY = "sk-test-SENTINEL-13"


# =========================================================================== helpers


def cfg_cb(config_dict: dict[str, Any], *, mode: str = "api_poll", enabled: bool = True, lookback_days: int = 2,
           llm: dict[str, Any] | None = None, **thresholds: Any) -> AppConfig:
    data = {**config_dict, "circleback": {"enabled": enabled, "mode": mode, "lookback_days": lookback_days}}
    if thresholds:
        data["thresholds"] = thresholds
    if llm:
        data["llm"] = llm
    return parse_config(data)


def at(day: str, hhmm: str = "10:00") -> datetime:
    """An instant on ``day`` at ``hhmm`` in the lead's time zone (IST)."""
    return datetime.fromisoformat(f"{day}T{hhmm}:00").replace(tzinfo=IST)


def meeting(mid: str, day: str, *, name: str = "Daily Standup", attendees: list[Any] | None = None,
            notes: str = "Alex: progress on #101 and #102. Blair: progress on #201.",
            transcript: list[dict[str, Any]] | None = None,
            updated: str | None = None, **extra: Any) -> dict[str, Any]:
    payload = {
        "id": mid,
        "name": name,
        "createdAt": f"{day}T04:00:00.000Z",  # 09:30 IST
        "updatedAt": updated or f"{day}T04:30:00.000Z",
        "duration": 900,
        "url": f"https://app.circleback.ai/meetings/{mid}",
        "attendees": attendees if attendees is not None else [
            {"name": "Alex Alpha", "email": ALEX}, {"name": "Blair Bravo", "email": BLAIR},
        ],
        "notes": notes,
        "actionItems": [{"id": 1, "title": "Share the rollout plan", "assignee": {"name": "Alex Alpha"}}],
        "transcript": transcript if transcript is not None else [],
    }
    payload.update(extra)
    return payload


def reply(items: list[int] | None = None, *, ratio: float = 0.1, unplanned: list[str] | None = None,
          blockers: list[str] | None = None, summary: str = "made progress") -> str:
    return json.dumps({
        "matched_items": [{"id": i, "summary": f"{summary} on {i}"} for i in items or []],
        "unplanned_work": unplanned or [],
        "blockers": blockers or [],
        "off_board_ratio": ratio,
    })


class ScriptedLLM(BaseLLMClient):
    """An in-process "local" LLM whose replies are scripted per team member display name."""

    def __init__(self, cfg: AppConfig, replies: dict[str, str | list[str]] | None = None) -> None:
        super().__init__(cfg.llm, base_url="http://scripted.invalid", http_client=httpx.Client())
        self.replies = {k: (list(v) if isinstance(v, list) else v) for k, v in (replies or {}).items()}
        self.prompts: list[str] = []

    def _complete(self, system: str, user: str) -> str:
        self.prompts.append(user)
        for name, scripted in self.replies.items():
            if f"Team member: {name} <" in user:
                if isinstance(scripted, list):
                    return scripted.pop(0) if len(scripted) > 1 else scripted[0]
                return scripted
        return reply()


def recs(db_path: Path, **filters: Any) -> dict[tuple[str, str], dict[str, Any]]:
    with db.session(db_path) as conn:
        return {(r["meeting_id"], r["member_email"]): r for r in db.list_reconciliations(conn, **filters)}


def stored_alerts(db_path: Path, day: str, *types: str) -> dict[tuple[str, int | None], dict[str, Any]]:
    with db.session(db_path) as conn:
        return {(a["member_email"], a["work_item_id"]): a for a in db.list_drift_alerts(conn, day)
                if a["alert_type"] in types}


def sign(body: bytes, secret: str = WEBHOOK_SECRET) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


@pytest.fixture
def no_sleep() -> list[float]:
    return []


# =========================================================================== Circleback REST client


def _page(entries: Any, *, next_link: str | None = None, headers: dict[str, str] | None = None) -> httpx.Response:
    h = dict(headers or {})
    if next_link:
        h["Link"] = f'<{next_link}>; rel="next"'
    return httpx.Response(200, json=entries, headers=h)


def test_poll_follows_link_pagination_filters_and_dedupes(respx_router: respx.MockRouter) -> None:
    seen_auth: list[str] = []

    def meetings(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers["Authorization"])
        if request.url.params.get("cursor") == "abc":
            return _page({"meetings": [meeting("m-1", MON), meeting("m-old", "2026-11-01")]})
        return _page([meeting("m-1", MON), meeting("m-2", MON, name="Design review")],
                     next_link="/api/meetings?cursor=abc")  # relative link, resolved against the request URL

    route = respx_router.get(url__startswith=f"{CB}/meetings").mock(side_effect=meetings)
    client = CirclebackClient(API_KEY, http_client=httpx.Client())
    result = client.fetch_recent_meetings(since=at("2026-12-06", "00:00"), name_filter="STANDUP")
    assert route.call_count == 2 and result.pages == 2 and not result.truncated
    assert [m["id"] for m in result.meetings] == ["m-1"]
    assert (result.seen, result.too_old, result.name_mismatch) == (3, 1, 1)  # duplicate m-1 counted once
    assert seen_auth == [f"Bearer {API_KEY}"] * 2


def test_poll_stops_once_a_newest_first_page_is_entirely_old(respx_router: respx.MockRouter) -> None:
    respx_router.get(f"{CB}/meetings").mock(return_value=_page(
        [meeting("m-9", "2026-11-03"), meeting("m-8", "2026-11-02")], next_link=f"{CB}/meetings?cursor=next"))
    later = respx_router.get(f"{CB}/meetings", params={"cursor": "next"}).mock(return_value=_page([]))
    result = CirclebackClient(API_KEY, http_client=httpx.Client()).fetch_recent_meetings(
        since=at(MON), name_filter="standup")
    assert result.meetings == [] and result.too_old == 2 and not later.called


@pytest.mark.parametrize("prefix", ["", "X-"])  # Circleback documents RateLimit-*; X-RateLimit-* is also read
@pytest.mark.parametrize("reset, expected_wait", [("1800000007", 7.0), ("5", 5.0), ("1800000007000", 7.0)])
def test_rate_limit_headers_pause_and_429_is_retried(
    respx_router: respx.MockRouter, no_sleep: list[float], reset: str, expected_wait: float, prefix: str
) -> None:
    calls = {"n": 0}

    def meetings(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return _page([meeting("m-1", MON)], next_link=f"{CB}/meetings?cursor=2",
                         headers={f"{prefix}RateLimit-Remaining": "0", f"{prefix}RateLimit-Reset": reset})
        if calls["n"] == 2:
            return httpx.Response(429, headers={"Retry-After": "2"})
        return _page([meeting("m-2", MON)])

    respx_router.get(url__startswith=f"{CB}/meetings").mock(side_effect=meetings)
    client = CirclebackClient(API_KEY, http_client=httpx.Client(), sleep=no_sleep.append, clock=lambda: 1.8e9)
    result = client.fetch_recent_meetings(since=at("2026-12-06", "00:00"))
    assert [m["id"] for m in result.meetings] == ["m-1", "m-2"]
    assert no_sleep == [expected_wait, 2.0]  # wait for the window reset, then honour Retry-After


def test_pagination_never_sends_the_key_to_another_host(respx_router: respx.MockRouter) -> None:
    respx_router.get(f"{CB}/meetings").mock(
        return_value=_page([meeting("m-1", MON)], next_link="https://evil.example.net/api/meetings?cursor=x"))
    evil = respx_router.get(url__startswith="https://evil.example.net").mock(return_value=_page([]))
    with pytest.raises(CirclebackApiError, match="non-Circleback URL"):
        CirclebackClient(API_KEY, http_client=httpx.Client()).fetch_recent_meetings(since=at("2026-12-06"))
    assert not evil.called


def test_circleback_auth_and_configuration_errors(respx_router: respx.MockRouter) -> None:
    with pytest.raises(CirclebackConfigurationError, match="CIRCLEBACK_API_KEY"):
        CirclebackClient(None)
    respx_router.get(f"{CB}/meetings").mock(return_value=httpx.Response(401, json={"error": "bad key"}))
    with pytest.raises(CirclebackAuthError) as exc:
        CirclebackClient(API_KEY, http_client=httpx.Client()).fetch_recent_meetings(since=at(MON))
    assert API_KEY not in str(exc.value)


def test_meeting_detail_and_best_effort_transcript(respx_router: respx.MockRouter) -> None:
    # Single-meeting resources are singular: /meeting/{id} and /meeting/{id}/transcript.
    respx_router.get(f"{CB}/meeting/m%2F1").mock(return_value=httpx.Response(200, json={"meeting": {"id": "m/1"}}))
    respx_router.get(f"{CB}/meeting/m%2F1/transcript").mock(return_value=httpx.Response(500, text="boom"))
    respx_router.get(f"{CB}/meeting/old").mock(return_value=httpx.Response(404))
    plural = respx_router.get(f"{CB}/meetings/old").mock(return_value=httpx.Response(200, json={"id": "old"}))
    respx_router.get(f"{CB}/meeting/gone").mock(return_value=httpx.Response(404))
    respx_router.get(f"{CB}/meetings/gone").mock(return_value=httpx.Response(404))
    segments = [{"speaker": "Alex Alpha", "text": "Done", "timestamp": 3}]
    respx_router.get(f"{CB}/meeting/m-2/transcript").mock(return_value=httpx.Response(200, json=segments))
    respx_router.get(f"{CB}/meeting/m-3/transcript").mock(return_value=httpx.Response(400, json={"error": "x"}))
    respx_router.get(f"{CB}/meeting/m-4/transcript").mock(return_value=httpx.Response(404))
    client = CirclebackClient(API_KEY, http_client=httpx.Client(), sleep=lambda _s: None)
    assert client.get_meeting("m/1") == {"id": "m/1"}
    assert client.get_meeting("old") == {"id": "old"} and plural.call_count == 1  # plural tried once on a 404
    assert client.get_meeting("gone") is None
    assert client.get_transcript("m-2") == segments
    assert client.get_transcript("m-3") is None and client.get_transcript("m-4") is None  # no transcript
    assert client.get_transcript("m/1") is None  # notes alone are enough; never fails the poll


# =========================================================================== payload parsing


def test_parse_meeting_maps_documented_fields() -> None:
    payload = {
        "id": 4321,
        "name": "  Daily   Standup ",
        "createdAt": "2026-12-07T20:00:00Z",  # 01:30 the next day in IST
        "updatedAt": "2026-12-07T21:00:00Z",
        "url": "javascript:alert(1)",
        "attendees": [
            {"name": "Alex Alpha", "email": "Dev.Alpha@Example.com"},
            {"name": "Alex Alpha", "email": "dev.alpha@example.com"},
            "qa.bravo@example.com",
            {"name": "Guest Person"},
        ],
        "notes": "## Updates\n- Alex: #101",
        "actionItems": [{"id": 1, "title": "Fix flaky test",
                         "assignee": {"name": "Blair Bravo", "email": "QA.Bravo@example.com"}}, {"title": ""}],
        "transcript": [
            {"speaker": "Alex Alpha", "text": "Worked on 101", "timestamp": 12.5},
            {"speaker": {"name": "Blair Bravo"}, "text": "Testing 201"},
            {"speaker": "Nobody", "text": "   "},
        ],
    }
    m = parse_meeting(payload, source="webhook", tz=IST)
    assert (m.meeting_id, m.name, m.meeting_date, m.source) == ("4321", "Daily Standup", "2026-12-08", "webhook")
    assert m.started_at == "2026-12-07T20:00:00+00:00" and m.remote_updated_at == "2026-12-07T21:00:00+00:00"
    assert m.url is None  # only https links are kept
    assert m.attendees == [{"name": "Alex Alpha", "email": ALEX}, {"name": None, "email": BLAIR},
                           {"name": "Guest Person", "email": None}]
    assert m.action_items == [{"title": "Fix flaky test", "assignee_name": "Blair Bravo", "assignee_email": BLAIR}]
    assert [(s["speaker"], s["timestamp"]) for s in m.transcript] == [("Alex Alpha", 12.5), ("Blair Bravo", None)]
    assert m.has_details

    before = m.content_sha256
    assert parse_meeting({**payload, "updatedAt": "2026-12-09T00:00:00Z"}, source="webhook", tz=IST).content_sha256 \
        == before  # metadata only
    assert parse_meeting({**payload, "notes": "edited"}, source="webhook", tz=IST).content_sha256 != before

    alt = parse_meeting({"meetingId": "x", "title": "Standup", "startedAt": 1_765_080_000_000}, source="file", tz=IST)
    assert (alt.meeting_id, alt.name, alt.meeting_date, alt.has_details) == ("x", "Standup", "2025-12-07", False)
    for bad in ({"name": "no id"}, ["not", "an", "object"], {"id": {"nested": 1}}):
        with pytest.raises(CirclebackPayloadError):
            parse_meeting(bad, source="file", tz=IST)


def test_verify_signature_is_hmac_sha256_hex_of_raw_body() -> None:
    body = b'{"id":"m-1"}'
    good = sign(body)
    assert verify_signature(WEBHOOK_SECRET, body, good)
    assert verify_signature(WEBHOOK_SECRET, body, good.upper())
    assert verify_signature(WEBHOOK_SECRET, body, f"sha256={good}")
    assert not verify_signature(WEBHOOK_SECRET, body + b" ", good)
    assert not verify_signature("other-secret", body, good)
    assert not verify_signature(WEBHOOK_SECRET, body, None)
    assert not verify_signature(WEBHOOK_SECRET, body, "")
    assert not verify_signature(None, body, good)
    assert not verify_signature(WEBHOOK_SECRET, body, "é" * 64)


# =========================================================================== speaker matching


def test_roster_matcher_precedence_and_refusals() -> None:
    roster = [
        {"email": ALEX, "display_name": "Alex Alpha"},
        {"email": BLAIR, "display_name": "Bravo, Blair (Contractor)"},
        {"email": "jonathan.smith@example.com", "display_name": "Jonathan Smith"},
        {"email": "build.bot@example.com", "display_name": "Build Bot"},
        {"email": "dana.kim@example.com", "display_name": "Dana Kim"},
        {"email": "dana.kin@example.com", "display_name": "Dana Kin"},
    ]
    m = rc.RosterMatcher(roster, 0.85, ["*.bot@example.com"])
    assert m.match(email="DEV.ALPHA@example.com").method == rc.MATCH_EMAIL
    hit = m.match(name="A. Alpha", email="dev.alpha@contractor.example")
    assert (hit.email, hit.method) == (ALEX, rc.MATCH_LOCAL_PART)
    hit = m.match(name="Blair Bravo")
    assert (hit.email, hit.method) == (BLAIR, rc.MATCH_NAME)
    assert m.match(name="Álex  ALPHA").method == rc.MATCH_NAME  # accents, case and spacing are ignored
    hit = m.match(name="Jonathon Smith")
    assert (hit.email, hit.method) == ("jonathan.smith@example.com", rc.MATCH_FUZZY) and 0.85 <= hit.score < 1
    assert m.match(name="Alex Alfa") is None  # 0.84 is below the 0.85 threshold
    assert m.match(name="Jordan Smythe") is None
    assert m.match(name="Dana Kit") is None  # equally close to two members: never guess
    assert m.match(name="Build Bot") is None and m.match(email="build.bot@example.com") is None  # excluded
    assert rc.RosterMatcher(roster, 0.8).match(name="Alex Alfa").email == ALEX  # threshold is configurable
    dupes = rc.RosterMatcher([{"email": "a@example.net", "display_name": "Sam Lee"},
                              {"email": "b@example.net", "display_name": "Sam Lee"}], 0.85)
    assert dupes.match(name="Sam Lee") is None


def test_participants_include_transcript_speakers() -> None:
    roster = [{"email": ALEX, "display_name": "Alex Alpha"}, {"email": BLAIR, "display_name": "Blair Bravo"}]
    mtg = parse_meeting(meeting("m-1", MON, attendees=[{"email": ALEX}, {"name": "Guest Person"}], transcript=[
        {"speaker": "Blair Bravo", "text": "I finished 201"}, {"speaker": "guest person", "text": "hi"},
        {"speaker": "Alex Alpha", "text": "Working on 101"},
    ]), source="file", tz=IST).to_row()
    found = rc.match_participants(mtg, rc.RosterMatcher(roster, 0.85))
    assert set(found.members) == {ALEX, BLAIR}
    assert found.members[BLAIR].method == rc.MATCH_NAME and found.speaker_labels[ALEX] == {"Alex Alpha"}
    assert found.unmatched == ["Guest Person"]
    prompt = rc.build_user_prompt(mtg, found.members[BLAIR], [wi(201, email=BLAIR, title="Regression <b>suite</b>")],
                                  found.speaker_labels[BLAIR])
    assert "- 201 | Task | Active | Regression <b>suite</b>" in prompt and "I finished 201" in prompt
    assert "Working on 101" not in prompt  # only this member's transcript lines
    assert "Team member: Blair Bravo <qa.bravo@example.com>" in prompt


# =========================================================================== LLM adapters

VALID = {"matched_items": [{"id": 101, "summary": "API done"}], "unplanned_work": [], "blockers": [],
         "off_board_ratio": 0.2}
EXTERNAL = {"allow_external_api": True, "redact_emails": True}


def _llm(config_dict: dict[str, Any], **llm: Any) -> AppConfig:
    return parse_config({**config_dict, "llm": llm})


def test_ollama_adapter_posts_chat_with_json_format(respx_router: respx.MockRouter, config_dict: dict) -> None:
    route = respx_router.post("http://ollama.test:11434/api/chat").mock(return_value=httpx.Response(
        200, json={"message": {"role": "assistant", "content": json.dumps(VALID)}, "done": True}))
    secrets = Secrets(_env_file=None, ollama_base_url="http://ollama.test:11434/")
    client = create_llm_client(parse_config(config_dict), secrets, http_client=httpx.Client())
    assert client.describe() == {"provider": "ollama", "model": "mistral-nemo", "mode": "local",
                                 "redact_emails": False}
    assert client.complete_json("Reply in JSON.", f"Member <{ALEX}>") == VALID
    body = json.loads(route.calls.last.request.content)
    assert body["model"] == "mistral-nemo" and body["stream"] is False and body["format"] == "json"
    assert body["options"] == {"temperature": 0.0, "num_predict": 1024}
    assert [m["role"] for m in body["messages"]] == ["system", "user"]
    assert ALEX in body["messages"][1]["content"]  # local inference: nothing leaves the machine, no redaction


def test_openai_adapter(respx_router: respx.MockRouter, config_dict: dict) -> None:
    route = respx_router.post("https://api.openai.com/v1/chat/completions").mock(return_value=httpx.Response(
        200, json={"choices": [{"message": {"role": "assistant", "content": json.dumps(VALID)}}]}))
    cfg = _llm(config_dict, provider="openai", model="gpt-4o-mini", **EXTERNAL)
    client = create_llm_client(cfg, Secrets(_env_file=None, openai_api_key=OPENAI_KEY), http_client=httpx.Client())
    assert client.complete_json("Reply in JSON.", "notes") == VALID
    request = route.calls.last.request
    body = json.loads(request.content)
    assert request.headers["Authorization"] == f"Bearer {OPENAI_KEY}"
    assert body["response_format"] == {"type": "json_object"} and body["max_completion_tokens"] == 1024
    assert body["model"] == "gpt-4o-mini" and body["temperature"] == 0.0


def test_openai_compatible_adapter_accepts_v1_base_and_no_key(
    respx_router: respx.MockRouter, config_dict: dict
) -> None:
    route = respx_router.post("https://llm-gateway.example.com/v1/chat/completions").mock(
        return_value=httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(VALID)}}]}))
    cfg = _llm(config_dict, provider="openai_compatible", model="local-llama",
               base_url="https://llm-gateway.example.com/v1/", **EXTERNAL)
    assert create_llm_client(cfg, Secrets(_env_file=None), http_client=httpx.Client()).complete_json("s", "u") == VALID
    request = route.calls.last.request
    assert "authorization" not in request.headers and json.loads(request.content)["max_tokens"] == 1024


def test_azure_openai_adapter(respx_router: respx.MockRouter, config_dict: dict) -> None:
    route = respx_router.post(
        "https://res.openai.azure.com/openai/deployments/gpt4o-dep/chat/completions",
        params={"api-version": "2024-10-21"},
    ).mock(return_value=httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(VALID)}}]}))
    cfg = _llm(config_dict, provider="azure_openai", model="gpt-4o-mini", base_url="https://res.openai.azure.com",
               azure={"deployment": "gpt4o-dep"}, **EXTERNAL)
    secrets = Secrets(_env_file=None, azure_openai_api_key="az-key-SENTINEL")
    assert create_llm_client(cfg, secrets, http_client=httpx.Client()).complete_json("s", "u") == VALID
    request = route.calls.last.request
    assert request.headers["api-key"] == "az-key-SENTINEL" and "authorization" not in request.headers
    assert json.loads(request.content)["response_format"] == {"type": "json_object"}


def test_gemini_adapter_keeps_the_key_out_of_the_url(respx_router: respx.MockRouter, config_dict: dict) -> None:
    text = json.dumps(VALID)
    route = respx_router.post(
        "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent"
    ).mock(return_value=httpx.Response(200, json={
        "candidates": [{"content": {"parts": [{"text": text[:20]}, {"text": text[20:]}]}}]}))
    cfg = _llm(config_dict, provider="gemini", model="models/gemini-2.0-flash", **EXTERNAL)
    secrets = Secrets(_env_file=None, gemini_api_key="gem-key-SENTINEL")
    assert create_llm_client(cfg, secrets, http_client=httpx.Client()).complete_json("sys", "u") == VALID
    request = route.calls.last.request
    body = json.loads(request.content)
    assert request.headers["x-goog-api-key"] == "gem-key-SENTINEL" and "SENTINEL" not in str(request.url)
    assert body["generationConfig"]["responseMimeType"] == "application/json"
    assert body["systemInstruction"] == {"parts": [{"text": "sys"}]}


def test_anthropic_adapter_parses_fenced_json(respx_router: respx.MockRouter, config_dict: dict) -> None:
    content = f"Here is the extraction:\n```json\n{json.dumps(VALID)}\n```\nLet me know!"
    route = respx_router.post("https://api.anthropic.com/v1/messages").mock(return_value=httpx.Response(
        200, json={"content": [{"type": "text", "text": content}], "stop_reason": "end_turn"}))
    cfg = _llm(config_dict, provider="anthropic", model="claude-haiku-5-5", **EXTERNAL)
    secrets = Secrets(_env_file=None, llm_api_key="ant-key-SENTINEL", anthropic_api_key="ignored")
    assert create_llm_client(cfg, secrets, http_client=httpx.Client()).complete_json("sys", "u") == VALID
    request = route.calls.last.request
    body = json.loads(request.content)
    assert request.headers["x-api-key"] == "ant-key-SENTINEL"  # LLM_API_KEY wins over the provider variable
    assert request.headers["anthropic-version"] == "2023-06-01"
    assert body["system"] == "sys" and body["max_tokens"] == 1024 and body["messages"][0]["role"] == "user"


@pytest.mark.parametrize("text, expected", [
    ('{"a": 1}', {"a": 1}),
    ('```json\n{"a": 1}\n```', {"a": 1}),
    ('Sure! {"a": {"b": "}"}, "c": "{x"} trailing', {"a": {"b": "}"}, "c": "{x"}),
    ('{broken} then {"a": 2}', {"a": 2}),
])
def test_extract_json_object(text: str, expected: dict) -> None:
    assert extract_json_object(text) == expected


@pytest.mark.parametrize("text", ["", "   ", "no json here", "[1, 2]", '{"unterminated": 1', None])
def test_extract_json_object_rejects(text: Any) -> None:
    with pytest.raises(LLMResponseError):
        extract_json_object(text)


# =========================================================================== guardrails


def test_external_provider_is_refused_at_config_load(config_dict: dict) -> None:
    for provider in ("openai", "azure_openai", "gemini", "anthropic", "openai_compatible"):
        with pytest.raises(ConfigError, match="allow_external_api"):
            parse_config({**config_dict, "llm": {"provider": provider, "model": "m", "base_url": "https://llm.example.net"}})


def test_external_provider_is_refused_by_the_client_factory_and_before_every_call(
    respx_router: respx.MockRouter, config_dict: dict
) -> None:
    route = respx_router.post("https://api.anthropic.com/v1/messages").mock(
        return_value=httpx.Response(200, json={"content": [{"type": "text", "text": json.dumps(VALID)}]}))
    secrets = Secrets(_env_file=None, anthropic_api_key="ant-key")
    bypass = LLMConfig.model_construct(  # skips validation, as a buggy caller might
        provider="anthropic", model="claude-haiku-5-5", base_url=None, allow_external_api=False, redact_emails=True,
        temperature=0.0, timeout_seconds=5.0, max_output_tokens=100, azure=None,
    )
    with pytest.raises(ExternalLLMNotAllowedError):
        create_llm_client(bypass, secrets)
    with pytest.raises(ExternalLLMNotAllowedError):
        AnthropicClient(bypass, base_url="https://api.anthropic.com", api_key="ant-key")

    client = create_llm_client(_llm(config_dict, provider="anthropic", model="claude-haiku-5-5", **EXTERNAL),
                               secrets, http_client=httpx.Client())
    client.config.allow_external_api = False  # e.g. config object mutated at runtime
    with pytest.raises(ExternalLLMNotAllowedError):
        client.complete_json("s", "u")
    assert not route.called

    with pytest.raises(LLMConfigurationError, match="ANTHROPIC_API_KEY"):
        create_llm_client(_llm(config_dict, provider="anthropic", model="m", **EXTERNAL), Secrets(_env_file=None))


def test_external_calls_redact_emails_and_restore_them_locally(
    respx_router: respx.MockRouter, config_dict: dict
) -> None:
    answer = {**VALID, "blockers": ["Waiting on MEMBER_2 for review"], "unplanned_work": ["Helped MEMBER_10"]}
    route = respx_router.post("https://api.openai.com/v1/chat/completions").mock(return_value=httpx.Response(
        200, json={"choices": [{"message": {"content": json.dumps(answer)}}]}))
    cfg = _llm(config_dict, provider="openai", model="gpt-4o-mini", **EXTERNAL)
    client = create_llm_client(cfg, Secrets(_env_file=None, openai_api_key=OPENAI_KEY), http_client=httpx.Client())
    others = [f"person{i}@example.com" for i in range(3, 11)]
    redactor = EmailRedactor([ALEX, BLAIR, *others])
    result = client.complete_json(f"System about {ALEX}", f"Team member: Alex <{ALEX}>; ask {BLAIR} or "
                                  "Someone.Else@Corp.example.org", redactor=redactor)
    sent = route.calls.last.request.content.decode()
    assert "@" not in sent and "MEMBER_1" in sent and "MEMBER_2" in sent and "MEMBER_11" in sent
    assert result["blockers"] == [f"Waiting on {BLAIR} for review"]
    assert result["unplanned_work"] == ["Helped person10@example.com"]  # MEMBER_10 is not MEMBER_1 + "0"
    assert redactor.mapping["MEMBER_11"] == "someone.else@corp.example.org"

    plain = _llm(config_dict, provider="openai", model="gpt-4o-mini", allow_external_api=True, redact_emails=False)
    create_llm_client(plain, Secrets(_env_file=None, openai_api_key=OPENAI_KEY),
                      http_client=httpx.Client()).complete_json("s", f"<{ALEX}>")
    assert ALEX in route.calls.last.request.content.decode()  # explicitly configured: sent as-is


def test_llm_http_errors_never_echo_the_api_key(respx_router: respx.MockRouter, config_dict: dict) -> None:
    respx_router.post("https://api.openai.com/v1/chat/completions").mock(return_value=httpx.Response(
        401, json={"error": f"Incorrect API key provided: {OPENAI_KEY}"}))
    cfg = _llm(config_dict, provider="openai", model="gpt-4o-mini", **EXTERNAL)
    client = create_llm_client(cfg, Secrets(_env_file=None, openai_api_key=OPENAI_KEY), http_client=httpx.Client())
    with pytest.raises(LLMUnavailableError) as exc:
        client.complete_json("s", "u")
    assert OPENAI_KEY not in str(exc.value) and "401" in str(exc.value)


# =========================================================================== extraction + pipeline


@pytest.fixture
def team_snapshot(db_path: Path) -> Path:
    put_snapshot(db_path, MON, [
        wi(101, changed=changed_on("2026-12-01")), wi(102, changed=changed_on("2026-12-01")),
        wi(201, email=BLAIR, changed=changed_on(MON)),
    ])
    return db_path


def test_invalid_output_is_retried_once_then_recorded_and_the_pipeline_continues(
    team_snapshot: Path, config_dict: dict, secrets: Secrets
) -> None:
    cfg = cfg_cb(config_dict)
    llm = ScriptedLLM(cfg, {
        "Alex Alpha": ["Sorry, I cannot help with that.", reply([101, 999, 101, 201])],
        "Blair Bravo": ['{"matched_items": [], "off_board_ratio": 7}', '{"off_board_ratio": "lots"}'],
    })
    summary = run_circleback_ingest(cfg, secrets, team_snapshot, payloads=[meeting("m-1", MON)], llm=llm,
                                    now=at(MON))
    assert (summary.status, summary.meetings_new, summary.members_reconciled, summary.members_failed) == \
        ("success", 1, 1, 1)
    rows = recs(team_snapshot)
    alex, blair = rows[("m-1", ALEX)], rows[("m-1", BLAIR)]
    assert (alex["status"], alex["attempts"], alex["snapshot_date"], alex["match_method"]) == \
        ("success", 2, MON, rc.MATCH_EMAIL)
    assert [m["id"] for m in alex["matched_items"]] == [101] and alex["dropped_item_ids"] == [201, 999]
    assert (blair["status"], blair["attempts"], blair["off_board_ratio"]) == ("failed", 2, None)
    assert "off_board_ratio" in blair["error"] and blair["error"].startswith("Invalid LLM output after 2 attempts")
    assert "previous reply was rejected" in llm.prompts[1] and "previous reply" not in llm.prompts[0]
    assert (alex["llm_provider"], alex["llm_mode"]) == ("ollama", "local")

    calls = len(llm.prompts)
    again = run_circleback_ingest(cfg, secrets, team_snapshot, payloads=[meeting("m-1", MON)], llm=llm,
                                  now=at(MON, "11:00"))
    assert (again.meetings_unchanged, again.members_up_to_date, again.members_failed) == (1, 1, 1)
    assert len(llm.prompts) == calls + 2 and all("Blair Bravo <" in p for p in llm.prompts[calls:])  # only retries
    forced = run_circleback_ingest(cfg, secrets, team_snapshot, payloads=[meeting("m-1", MON)], llm=llm,
                                   now=at(MON, "12:00"), force=True)
    assert forced.members_up_to_date == 0


def test_changed_meeting_content_requeues_reconciliation(
    team_snapshot: Path, config_dict: dict, secrets: Secrets
) -> None:
    cfg = cfg_cb(config_dict)
    llm = ScriptedLLM(cfg, {"Alex Alpha": reply([101]), "Blair Bravo": reply([201])})
    run_circleback_ingest(cfg, secrets, team_snapshot, payloads=[meeting("m-1", MON)], llm=llm, now=at(MON))
    first = len(llm.prompts)
    summary = run_circleback_ingest(cfg, secrets, team_snapshot, payloads=[meeting("m-1", MON, notes="edited")],
                                    llm=llm, now=at(MON, "11:00"))
    assert summary.meetings_updated == 1 and summary.members_reconciled == 2 and len(llm.prompts) == first + 2


def test_llm_outage_stops_calling_and_marks_the_run_failed(
    respx_router: respx.MockRouter, team_snapshot: Path, config_dict: dict
) -> None:
    route = respx_router.post("http://ollama.test:11434/api/chat").mock(side_effect=httpx.ConnectError("refused"))
    cfg = cfg_cb(config_dict)
    secrets = Secrets(_env_file=None, ollama_base_url="http://ollama.test:11434")
    llm = create_llm_client(cfg, secrets, http_client=httpx.Client(), sleep=lambda _s: None)
    summary = run_circleback_ingest(cfg, secrets, team_snapshot, payloads=[meeting("m-1", MON)], llm=llm,
                                    now=at(MON))
    assert summary.status == "failed" and "Is Ollama running" in summary.error
    assert route.call_count == 2  # one member, transport retries; the second member never calls
    rows = recs(team_snapshot)
    assert {r["status"] for r in rows.values()} == {"failed"}
    assert sorted(r["attempts"] for r in rows.values()) == [0, 1]
    with db.session(team_snapshot) as conn:
        run = db.latest_run(conn, standup_ingest.RUN_TYPE, status="failed")
    assert run is not None and run["summary"]["members_failed"] == 2
    with db.session(team_snapshot) as conn:
        assert db.get_meeting(conn, "m-1") is not None  # stored; retried on the next run


def test_meetings_without_a_snapshot_or_outside_the_filter(db_path: Path, config_dict: dict, secrets: Secrets) -> None:
    cfg = cfg_cb(config_dict)
    llm = ScriptedLLM(cfg)
    summary = run_circleback_ingest(cfg, secrets, db_path, llm=llm, now=at(MON), payloads=[
        meeting("m-1", MON), meeting("m-2", MON, name="Quarterly planning")])
    assert summary.meetings_new == 1 and summary.meetings_ignored == 1
    assert summary.meetings_without_snapshot == ["m-1"] and llm.prompts == []
    with pytest.raises(CirclebackDisabledError):
        run_circleback_ingest(cfg_cb(config_dict, enabled=False), secrets, db_path, payloads=[])


# =========================================================================== deterministic cross-checks


def test_focus_deviation_needs_off_board_effort_and_a_still_board(
    team_snapshot: Path, config_dict: dict, secrets: Secrets
) -> None:
    cfg = cfg_cb(config_dict)
    llm = ScriptedLLM(cfg, {
        "Alex Alpha": reply(ratio=0.8, unplanned=["Production incident"]),  # committed items idle since 12-01
        "Blair Bravo": reply([201], ratio=0.9),  # but #201 changed today: the board moved
    })
    summary = run_circleback_ingest(cfg, secrets, team_snapshot, payloads=[meeting("m-1", MON)], llm=llm,
                                    now=at(MON))
    assert summary.alerts == 1 and summary.alert_dates == [MON]
    alerts = stored_alerts(team_snapshot, MON, rc.ALERT_FOCUS)
    assert set(alerts) == {(ALEX, None)}
    alert = alerts[(ALEX, None)]
    assert alert["severity"] == "high"  # 0.8 ≥ (1 + 0.5) / 2
    assert alert["details"]["committed_item_ids"] == [101, 102]
    assert alert["details"]["movement_window_start"] == "2026-12-04"  # previous working day (Friday)
    assert alert["details"]["unplanned_work"] == ["Production incident"]
    assert "80% of reported effort was off the board" in alert["summary"]

    llm.replies["Alex Alpha"] = reply(ratio=0.6)
    run_circleback_ingest(cfg, secrets, team_snapshot, payloads=[meeting("m-1", MON)], llm=llm, now=at(MON),
                          force=True)
    assert stored_alerts(team_snapshot, MON, rc.ALERT_FOCUS)[(ALEX, None)]["severity"] == "medium"
    llm.replies["Alex Alpha"] = reply(ratio=0.4)
    run_circleback_ingest(cfg, secrets, team_snapshot, payloads=[meeting("m-1", MON)], llm=llm, now=at(MON),
                          force=True)
    assert stored_alerts(team_snapshot, MON, rc.ALERT_FOCUS) == {}  # below focus_drift_ratio: alert withdrawn


def _two_day_board(db_path: Path, *, tue_remaining: float = 4.0, tue_state: str = "Active") -> None:
    put_snapshot(db_path, MON, [wi(101, changed=changed_on("2026-12-01")), wi(201, email=BLAIR)])
    put_snapshot(db_path, TUE, [
        wi(101, rw=tue_remaining, state=tue_state, changed=changed_on("2026-12-01")),
        wi(201, email=BLAIR, rw=2.0, changed=changed_on(TUE)),  # Blair burned effort: real board movement
    ])


def test_silent_slippage_after_consecutive_standups_without_board_change(
    db_path: Path, config_dict: dict, secrets: Secrets
) -> None:
    _two_day_board(db_path)
    cfg = cfg_cb(config_dict)
    evaluate_drift(cfg, db_path, snapshot_date=TUE)  # Phase 2 alerts first (stall on #101)
    llm = ScriptedLLM(cfg, {"Alex Alpha": reply([101], summary="nearly done"), "Blair Bravo": reply([201])})
    summary = run_circleback_ingest(cfg, secrets, db_path, llm=llm, now=at(TUE),
                                    payloads=[meeting("m-mon", MON), meeting("m-tue", TUE)])
    assert summary.members_reconciled == 4 and summary.alert_dates == [MON, TUE]
    assert stored_alerts(db_path, MON, rc.ALERT_SLIPPAGE) == {}  # one standup is not a streak
    slips = stored_alerts(db_path, TUE, rc.ALERT_SLIPPAGE)
    assert set(slips) == {(ALEX, 101)}  # Blair's remaining work changed on the board
    slip = slips[(ALEX, 101)]
    assert slip["severity"] == "medium"
    assert slip["details"]["meeting_dates"] == [MON, TUE] and slip["details"]["unchanged_since_snapshot"] == MON
    assert slip["details"]["reported"] == ["nearly done on 101"] * 2
    assert "2 consecutive standups" in slip["summary"] and "still Active, 4h remaining" in slip["summary"]
    assert stored_alerts(db_path, TUE, de.ALERT_STALL)  # the other pipeline's alerts survive the upsert

    evaluate_drift(cfg, db_path, snapshot_date=TUE)  # and the drift pipeline keeps the standup alerts
    assert stored_alerts(db_path, TUE, rc.ALERT_SLIPPAGE)
    with db.session(db_path) as conn:
        digest = db.get_digest(conn, TUE)
    payload = digest["payload"]
    assert payload["uses_standups"] and payload["counts"]["alerts_by_type"][rc.ALERT_SLIPPAGE] == 1
    assert "silent slippage" in render_markdown(payload) and "LLM-extracted standup notes" in digest["markdown"]
    assert "cross-check LLM-extracted" in digest["html"]


@pytest.mark.parametrize("board", [{"tue_remaining": 2.0}, {"tue_state": "Resolved"}])
def test_no_silent_slippage_when_the_board_changed(
    db_path: Path, config_dict: dict, secrets: Secrets, board: dict[str, Any]
) -> None:
    _two_day_board(db_path, **board)
    cfg = cfg_cb(config_dict)
    llm = ScriptedLLM(cfg, {"Alex Alpha": reply([101])})
    run_circleback_ingest(cfg, secrets, db_path, llm=llm, now=at(TUE),
                          payloads=[meeting("m-mon", MON), meeting("m-tue", TUE)])
    assert stored_alerts(db_path, TUE, rc.ALERT_SLIPPAGE) == {}


def test_silent_slippage_threshold_and_broken_streaks(db_path: Path, config_dict: dict, secrets: Secrets) -> None:
    for day in (MON, TUE, WED):
        put_snapshot(db_path, day, [wi(101, changed=changed_on("2026-12-01"))])
    cfg = cfg_cb(config_dict, silent_slippage_standups=3, lookback_days=5)
    llm = ScriptedLLM(cfg, {"Alex Alpha": [reply([101]), reply([101]), reply([101])]})
    payloads = [meeting(f"m-{d}", d, attendees=[{"email": ALEX}]) for d in (MON, TUE, WED)]
    run_circleback_ingest(cfg, secrets, db_path, llm=llm, now=at(WED), payloads=payloads[:2])
    assert stored_alerts(db_path, TUE, rc.ALERT_SLIPPAGE) == {}  # 2 < 3
    run_circleback_ingest(cfg, secrets, db_path, llm=llm, now=at(WED), payloads=payloads[2:])
    assert stored_alerts(db_path, WED, rc.ALERT_SLIPPAGE)[(ALEX, 101)]["details"]["standup_count"] == 3

    llm.replies["Alex Alpha"] = reply([])  # Tuesday's notes are corrected: #101 was not mentioned after all
    summary = run_circleback_ingest(cfg, secrets, db_path, llm=llm, now=at(WED), payloads=[
        meeting("m-" + TUE, TUE, attendees=[{"email": ALEX}], notes="corrected")])
    assert (summary.meetings_updated, summary.members_reconciled, summary.members_up_to_date) == (1, 1, 2)
    assert [m["id"] for r in recs(db_path, member_email=ALEX).values() for m in r["matched_items"]] == [101, 101]
    assert stored_alerts(db_path, WED, rc.ALERT_SLIPPAGE) == {}  # Mon ✓, Tue ✗, Wed ✓: the streak is broken


# =========================================================================== API, webhook, dashboard, CLI


def _app(cfg: AppConfig, db_path: Path, **secret_values: Any) -> TestClient:
    return TestClient(create_app(config=cfg, secrets=Secrets(_env_file=None, **secret_values), db_path=str(db_path)))


@pytest.fixture
def scripted(monkeypatch: pytest.MonkeyPatch) -> Callable[[AppConfig, dict], ScriptedLLM]:
    """Make the pipeline's own client factory return a scripted LLM (for API, webhook and CLI paths)."""
    holder: dict[str, ScriptedLLM] = {}

    def install(cfg: AppConfig, replies: dict[str, Any]) -> ScriptedLLM:
        holder["llm"] = ScriptedLLM(cfg, replies)
        monkeypatch.setattr(standup_ingest, "create_llm_client", lambda *_a, **_k: holder["llm"])
        return holder["llm"]

    return install


def test_webhook_requires_a_valid_signature_and_reconciles_in_the_background(
    team_snapshot: Path, config_dict: dict, scripted: Callable
) -> None:
    cfg = cfg_cb(config_dict, mode="webhook", lookback_days=30)
    llm = scripted(cfg, {"Alex Alpha": reply([101]), "Blair Bravo": reply([201])})
    body = json.dumps(meeting("m-hook", MON)).encode()
    with _app(cfg, team_snapshot, circleback_webhook_secret=WEBHOOK_SECRET) as client:
        url = "/api/webhooks/circleback"
        assert client.post(url, content=body).status_code == 401
        assert client.post(url, content=body, headers={"X-Signature": "0" * 64}).status_code == 401
        assert client.post(url, content=body, headers={"X-Signature": sign(b"{}")}).status_code == 401
        assert client.post(url, content=body, headers={"X-Signature": sign(body, "wrong")}).status_code == 401
        assert recs(team_snapshot) == {} and llm.prompts == []

        res = client.post(url, content=body, headers={"X-Signature": sign(body)})
        assert res.status_code == 202
        assert res.json() == {"status": "accepted", "meeting_id": "m-hook", "stored": "new", "reason": None}
        assert {r["status"] for r in recs(team_snapshot).values()} == {"success"} and len(llm.prompts) == 2

        replay = client.post(url, content=body, headers={"X-Signature": sign(body)})
        assert replay.json()["stored"] == "unchanged" and len(llm.prompts) == 2  # dedupe on id + content

        other = json.dumps(meeting("m-plan", MON, name="Quarterly planning")).encode()
        res = client.post(url, content=other, headers={"X-Signature": sign(other)})
        assert res.status_code == 202 and res.json()["status"] == "ignored"
        bad = b"not json"
        assert client.post(url, content=bad, headers={"X-Signature": sign(bad)}).status_code == 422
        no_id = b'{"name": "Daily Standup"}'
        assert client.post(url, content=no_id, headers={"X-Signature": sign(no_id)}).status_code == 422
        huge = b"x" * (5 * 1024 * 1024 + 1)
        assert client.post(url, content=huge, headers={"X-Signature": sign(huge)}).status_code == 413
    with db.session(team_snapshot) as conn:
        assert db.get_meeting(conn, "m-plan") is None and db.get_meeting(conn, "m-hook")["source"] == "webhook"


def test_webhook_route_exists_only_in_webhook_mode_with_a_secret(db_path: Path, config_dict: dict) -> None:
    body = b"{}"
    headers = {"X-Signature": sign(body)}
    for cfg in (cfg_cb(config_dict, mode="api_poll"), cfg_cb(config_dict, mode="webhook", enabled=False)):
        with _app(cfg, db_path, circleback_webhook_secret=WEBHOOK_SECRET) as client:
            assert client.post("/api/webhooks/circleback", content=body, headers=headers).status_code == 404
    with _app(cfg_cb(config_dict, mode="webhook"), db_path) as client:
        assert client.post("/api/webhooks/circleback", content=body, headers=headers).status_code == 503


def test_ingest_api_polls_dedupes_and_renders_the_standups_tab(
    respx_router: respx.MockRouter, db_path: Path, config_dict: dict, scripted: Callable
) -> None:
    now = datetime.now(UTC)
    local_yesterday = (now.astimezone(IST) - timedelta(days=1)).date().isoformat()
    put_snapshot(db_path, local_yesterday, [wi(101), wi(201, email=BLAIR)])
    entry = {**meeting("m-live", MON), "createdAt": (now - timedelta(hours=1)).isoformat()}
    detail = {k: entry[k] for k in ("id", "notes", "actionItems", "attendees")}
    listing = {k: v for k, v in entry.items() if k not in ("notes", "actionItems", "transcript")}
    list_route = respx_router.get(f"{CB}/meetings").mock(return_value=_page([listing]))
    detail_route = respx_router.get(f"{CB}/meeting/m-live").mock(return_value=httpx.Response(200, json=detail))
    transcript_route = respx_router.get(f"{CB}/meeting/m-live/transcript").mock(return_value=httpx.Response(
        200, json={"transcript": [{"speaker": "Blair Bravo", "text": "Blocked on staging"}]}))
    cfg = cfg_cb(config_dict)
    llm = scripted(cfg, {"Alex Alpha": reply([101], ratio=0.3),
                         "Blair Bravo": reply([201], blockers=["<script>alert(1)</script> staging is down"])})
    with _app(cfg, db_path, circleback_api_key=API_KEY) as client:
        res = client.post("/api/ingest/circleback")
        assert res.status_code == 200, res.text
        body = res.json()
        assert (body["source"], body["meetings_new"], body["members_reconciled"]) == ("api_poll", 1, 2)
        assert "Blocked on staging" in next(p for p in llm.prompts if "Blair Bravo <" in p)

        again = client.post("/api/ingest/circleback").json()
        assert (again["meetings_unchanged"], again["members_up_to_date"]) == (1, 2)
        assert list_route.call_count == 2 and detail_route.call_count == 1 and transcript_route.call_count == 1

        api = client.get("/api/standups/recent").json()
        assert api["count"] == 2 and api["meeting_count"] == 1
        assert {r["member_email"] for r in api["reconciliations"]} == {ALEX, BLAIR}

        html = client.get("/").text
        assert 'id="panel-standups"' in html and 'data-action="/api/ingest/circleback /api/drift/evaluate"' in html
        assert "&lt;script&gt;alert(1)&lt;/script&gt; staging is down" in html
        assert "<script>alert(1)" not in html
        assert "Reconciled" in html and "matched by email" in html and "30%" in html
    for request in (c.request for c in list_route.calls):
        assert request.method == "GET"


def test_poll_uses_notes_from_the_list_and_keeps_meetings_whose_detail_is_missing(
    respx_router: respx.MockRouter, db_path: Path, config_dict: dict, secrets: Secrets
) -> None:
    now = at(MON, "12:00")
    with_notes = {k: v for k, v in meeting("m-notes", MON).items() if k != "transcript"}
    without_notes = {k: v for k, v in meeting("m-bare", MON).items() if k not in ("notes", "transcript")}
    respx_router.get(f"{CB}/meetings").mock(return_value=_page([with_notes, without_notes]))
    detail_with_notes = respx_router.get(f"{CB}/meeting/m-notes").mock(return_value=httpx.Response(500))
    respx_router.get(f"{CB}/meeting/m-bare").mock(return_value=httpx.Response(404))
    respx_router.get(f"{CB}/meetings/m-bare").mock(return_value=httpx.Response(404))
    respx_router.get(url__regex=rf"{CB}/meeting/[^/]+/transcript").mock(return_value=httpx.Response(404))
    cfg = cfg_cb(config_dict)
    with CirclebackClient(API_KEY, http_client=httpx.Client(), sleep=lambda _s: None) as client:
        summary = run_circleback_ingest(cfg, secrets, db_path, circleback=client, llm=ScriptedLLM(cfg), now=now)
    assert summary.status == "success" and summary.meetings_new == 2 and not detail_with_notes.called
    with db.session(db_path) as conn:
        assert db.get_meeting(conn, "m-notes")["notes"] == meeting("m-notes", MON)["notes"]
        assert db.get_meeting(conn, "m-bare")["action_items"]  # kept from the list entry


def test_meeting_before_the_first_ado_sync_uses_the_earliest_later_snapshot(
    db_path: Path, config_dict: dict, secrets: Secrets
) -> None:
    put_snapshot(db_path, TUE, [wi(101), wi(201, email=BLAIR)])  # first sync is the day after the standup
    cfg = cfg_cb(config_dict)
    llm = ScriptedLLM(cfg, {"Alex Alpha": reply([101])})
    summary = run_circleback_ingest(cfg, secrets, db_path, llm=llm, now=at(TUE, "12:00"),
                                    payloads=[meeting("m-1", MON)])
    assert summary.meetings_without_snapshot == [] and summary.members_reconciled == 2
    rec = recs(db_path)[("m-1", ALEX)]
    assert (rec["meeting_date"], rec["snapshot_date"]) == (MON, TUE)
    assert [m["id"] for m in rec["matched_items"]] == [101]


def test_meetings_that_produce_no_updates_say_why(
    team_snapshot: Path, config_dict: dict, secrets: Secrets, caplog: pytest.LogCaptureFixture
) -> None:
    cfg = cfg_cb(config_dict)
    llm = ScriptedLLM(cfg)
    strangers = [{"name": "Guest <b>Person</b>", "email": "guest@partner.example"},
                 {"name": "Build Bot", "email": "build.bot@example.com"}]  # excluded by *.bot@example.com
    payloads = [
        meeting("m-strangers", MON, attendees=strangers),
        meeting("m-empty", MON, notes="", actionItems=[]),
        meeting("m-nobody", MON, attendees=[]),
        meeting("m-ok", MON),
    ]
    with caplog.at_level("WARNING", logger="app.services.standup_ingest"):
        summary = run_circleback_ingest(cfg, secrets, team_snapshot, llm=llm, now=at(MON, "12:00"),
                                        payloads=payloads)
    assert summary.meetings_without_members == ["m-strangers", "m-nobody"]
    assert summary.meetings_without_content == ["m-empty"]
    assert summary.members_reconciled == 2 and len(llm.prompts) == 2  # only m-ok reached the LLM
    assert summary.unmatched_participants == ["Guest <b>Person</b>"]
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "2 where no participant is on the ADO roster" in logged and "1 with no notes" in logged
    assert "Guest" not in logged and "@" not in logged  # counts only: no names or emails in the logs

    with _app(cfg, team_snapshot) as client:
        html = client.get("/").text
        meetings = {m["meeting_id"]: m for m in client.get("/api/standups/recent").json()["meetings"]}
    assert {k: m["state"] for k, m in meetings.items()} == {
        "m-strangers": "no_roster_match", "m-empty": "no_content", "m-nobody": "no_participants",
        "m-ok": "reconciled"}
    assert meetings["m-strangers"]["not_on_roster"] == ["Guest <b>Person</b>"]
    assert meetings["m-strangers"]["excluded"] == ["Build Bot"]
    assert 'id="standup-meetings"' in html and "No roster match" in html and "No notes yet" in html
    assert "Guest &lt;b&gt;Person&lt;/b&gt;" in html and "Guest <b>Person</b>" not in html
    assert "guest@partner.example" in html  # attendee emails shown to compare with the Team tab


def test_ingest_api_errors(
    respx_router: respx.MockRouter, team_snapshot: Path, config_dict: dict, scripted: Callable
) -> None:
    with _app(cfg_cb(config_dict, enabled=False), team_snapshot) as client:
        assert client.post("/api/ingest/circleback").status_code == 409
    with _app(cfg_cb(config_dict), team_snapshot) as client:  # api_poll without CIRCLEBACK_API_KEY
        res = client.post("/api/ingest/circleback")
        assert res.status_code == 503 and "CIRCLEBACK_API_KEY" in res.json()["detail"]
    respx_router.get(f"{CB}/meetings").mock(return_value=httpx.Response(401))
    with _app(cfg_cb(config_dict), team_snapshot, circleback_api_key=API_KEY) as client:
        assert client.post("/api/ingest/circleback").status_code == 502

    cfg = cfg_cb(config_dict, mode="webhook", lookback_days=30)
    with db.session(team_snapshot) as conn, db.transaction(conn):
        db.upsert_meeting(conn, parse_meeting(meeting("m-1", MON), source="webhook", tz=IST).to_row(), now="x")
    respx_router.post("http://ollama.test:11434/api/chat").mock(side_effect=httpx.ConnectError("refused"))
    with _app(cfg, team_snapshot, ollama_base_url="http://ollama.test:11434") as client:
        res = client.post("/api/ingest/circleback")  # webhook mode: reconciles stored meetings, no polling
        assert res.status_code == 502 and res.json()["detail"].startswith("LLM unavailable")
        html = client.get("/").text
        assert "Last standup ingestion failed" in html and "Failed" in html


def test_dashboard_standups_tab_when_disabled(team_snapshot: Path, config_dict: dict) -> None:
    with _app(parse_config(config_dict), team_snapshot) as client:
        html = client.get("/").text
    assert 'id="panel-standups"' in html and "Circleback ingestion is off" in html
    assert "/api/ingest/circleback" not in html


def test_cli_ingest_circleback_from_file(
    team_snapshot: Path, config_dict: dict, tmp_path: Path, capsys: pytest.CaptureFixture, scripted: Callable
) -> None:
    cfg_path = tmp_path / "lead-config.yaml"
    cfg_path.write_text(yaml.safe_dump({**config_dict, "circleback": {"enabled": True, "mode": "webhook",
                                                                       "lookback_days": 30}}), encoding="utf-8")
    meeting_file = tmp_path / "meetings.json"
    meeting_file.write_text(json.dumps([meeting("m-1", MON), meeting("m-2", MON, name="Retro")]), encoding="utf-8")
    scripted(cfg_cb(config_dict), {"Alex Alpha": reply([101])})
    argv = ["--config", str(cfg_path), "--db", str(team_snapshot), "ingest-circleback", "--file", str(meeting_file)]
    assert cli.main(argv) == 0
    out = json.loads(capsys.readouterr().out)
    assert (out["source"], out["meetings_new"], out["meetings_ignored"], out["members_reconciled"]) == \
        ("file", 1, 1, 2)
    (tmp_path / "broken.json").write_text("{", encoding="utf-8")
    assert cli.main([*argv[:-1], str(tmp_path / "broken.json")]) == 2
    assert "cannot read meeting file" in capsys.readouterr().err

    cfg_path.write_text(yaml.safe_dump(config_dict), encoding="utf-8")  # circleback disabled
    assert cli.main(argv) == 2 and "disabled" in capsys.readouterr().err


# =========================================================================== schema


def test_migration_from_phase2_schema_keeps_alerts(tmp_path: Path) -> None:
    path = tmp_path / "p2.db"
    with db.session(path) as conn, db.transaction(conn):
        for statements in db.MIGRATIONS[:3]:
            for statement in statements:
                conn.execute(statement)
        conn.execute("PRAGMA user_version = 3")
        conn.execute("INSERT INTO drift_alerts (snapshot_date, alert_type, severity, summary, details_json, "
                     "created_at, updated_at) VALUES (?, 'stall', 'high', 's', '{}', 'x', 'x')", (MON,))
    assert db.init_db(path) == db.LATEST_SCHEMA_VERSION >= 4
    with db.session(path) as conn:
        assert len(db.list_drift_alerts(conn, MON)) == 1
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {"circleback_meetings", "standup_reconciliations"} <= tables
        with pytest.raises(sqlite3.IntegrityError), db.transaction(conn):
            conn.execute("INSERT INTO standup_reconciliations (meeting_id, member_email, meeting_date, snapshot_date, "
                         "match_method, matched_items_json, unplanned_work_json, blockers_json, "
                         "dropped_item_ids_json, llm_provider, llm_model, llm_mode, attempts, status, meeting_sha256, "
                         "created_at, updated_at) VALUES ('nope', 'a@b.c', ?, ?, 'email', '[]', '[]', '[]', '[]', "
                         "'ollama', 'm', 'local', 1, 'success', 'h', 'x', 'x')", (MON, MON))  # FK: no meeting


def test_standup_alert_types_are_owned_by_the_reconciler() -> None:
    assert set(rc.STANDUP_ALERT_TYPES) == {rc.ALERT_FOCUS, rc.ALERT_SLIPPAGE}
    assert not set(rc.STANDUP_ALERT_TYPES) & set(de.DETERMINISTIC_ALERT_TYPES)


def test_dashboard_tab_panels_are_siblings(team_snapshot: Path, config_dict: dict) -> None:
    """Every tab panel must be top-level: a panel nested in a hidden one never shows."""
    from html.parser import HTMLParser

    class Panels(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.stack: list[str | None] = []
            self.nested: list[tuple[str, list[str]]] = []
            self.seen: list[str] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            if tag != "section":
                return
            a = dict(attrs)
            panel = a.get("id") if a.get("role") == "tabpanel" else None
            if panel:
                self.seen.append(panel)
                open_panels = [p for p in self.stack if p]
                if open_panels:
                    self.nested.append((panel, open_panels))
            self.stack.append(panel)

        def handle_endtag(self, tag: str) -> None:
            if tag == "section":
                self.stack.pop()

    with _app(cfg_cb(config_dict), team_snapshot) as client:
        parser = Panels()
        parser.feed(client.get("/").text)
    assert parser.seen == ["panel-overview", "panel-items", "panel-team", "panel-drift", "panel-standups",
                           "panel-reports", "panel-notifications"]
    assert parser.nested == [] and parser.stack == []
