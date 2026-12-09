"""Phase 3 orchestration: Circleback ingestion → per-member LLM reconciliation → standup alerts.

Where meetings come from:

* ``api_poll`` (``circleback.mode: api_poll``): list recent meetings, then fetch details for new
  or changed ones (dedupe on meeting id and Circleback's ``updatedAt``).
* ``webhook``: the route verifies ``X-Signature`` and stores the meeting (:func:`store_payloads`),
  then reconciles it in the background.
* ``file``: ``python -m app.cli ingest-circleback --file meeting.json`` (offline import).

Every run then reconciles pending work for meetings within ``circleback.lookback_days``: members
never reconciled, reconciliations that failed, and meetings whose content changed. The LLM is
never called while a SQLite write transaction is open. If the LLM is unreachable, the remaining
members are recorded as failed without calling it again, and the run is marked failed.
"""

from __future__ import annotations

import logging
import threading
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from app import db
from app.clients.circleback_client import (
    CirclebackClient,
    name_matches,
    parse_meeting,
    parse_timestamp,
)
from app.clients.llm_client import BaseLLMClient, EmailRedactor, LLMUnavailableError, create_llm_client
from app.config import AppConfig, Secrets
from app.services import mentions
from app.services import reconciler as rc

logger = logging.getLogger(__name__)

RUN_TYPE = "circleback_ingest"
LOCK_WAIT_SECONDS = 600.0
MAX_LISTED_PARTICIPANTS = 50
_ingest_lock = threading.Lock()


class CirclebackDisabledError(Exception):
    """``circleback.enabled`` is false."""


class IngestAlreadyRunning(Exception):
    """Another Circleback ingestion holds the lock."""


@dataclass
class StoreResult:
    meeting_id: str
    status: str  # 'new' | 'updated' | 'unchanged' | 'ignored'
    name: str
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class IngestSummary:
    run_id: int
    source: str  # 'api_poll' | 'webhook' | 'file' | 'pending'
    status: str = "success"
    pages: int = 0
    truncated: bool = False
    meetings_fetched: int = 0
    meetings_new: int = 0
    meetings_updated: int = 0
    meetings_unchanged: int = 0
    meetings_ignored: int = 0
    meetings_reconciled: int = 0
    members_reconciled: int = 0
    members_failed: int = 0
    members_up_to_date: int = 0
    dropped_item_ids: int = 0
    unmentioned_item_ids: int = 0  # listed by the LLM but never referred to in the meeting, so left out
    unmatched_participants: list[str] = field(default_factory=list)
    meetings_without_snapshot: list[str] = field(default_factory=list)
    meetings_without_content: list[str] = field(default_factory=list)  # no notes, action items or transcript yet
    meetings_without_members: list[str] = field(default_factory=list)  # nobody in it is on the ADO roster
    alerts: int = 0
    alert_dates: list[str] = field(default_factory=list)
    llm: dict[str, Any] | None = None
    error: str | None = None

    def count_store(self, status: str) -> None:
        attr = f"meetings_{status}"
        setattr(self, attr, getattr(self, attr) + 1)

    def skipped_reasons(self) -> list[str]:
        """Counts only (no names): why stored meetings produced no member updates."""
        reasons = []
        if self.meetings_without_snapshot:
            reasons.append(f"{len(self.meetings_without_snapshot)} with no ADO snapshot yet (run Sync ADO)")
        if self.meetings_without_content:
            reasons.append(f"{len(self.meetings_without_content)} with no notes or transcript yet")
        if self.meetings_without_members:
            reasons.append(f"{len(self.meetings_without_members)} where no participant is on the ADO roster")
        return reasons

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _today(cfg: AppConfig, now: datetime) -> date:
    return now.astimezone(cfg.tz).date()


def _stamp(now: datetime) -> str:
    return now.astimezone(UTC).isoformat(timespec="seconds")


def store_payloads(
    cfg: AppConfig,
    db_path: str | Path,
    payloads: Sequence[Any],
    *,
    source: str,
    now: datetime | None = None,
) -> list[StoreResult]:
    """Parse, filter by ``meeting_name_filter`` and store meetings. Raises ``CirclebackPayloadError``."""
    current = now or datetime.now(UTC)
    meetings = [parse_meeting(p, source=source, tz=cfg.tz, today=_today(cfg, current)) for p in payloads]
    results = []
    for meeting in meetings:
        if not name_matches(meeting.name, cfg.circleback.meeting_name_filter):
            results.append(StoreResult(meeting.meeting_id, "ignored", meeting.name,
                                       "name does not match circleback.meeting_name_filter"))
            continue
        with db.session(db_path) as conn, db.transaction(conn):
            status = db.upsert_meeting(conn, meeting.to_row(), now=_stamp(current))
        results.append(StoreResult(meeting.meeting_id, status, meeting.name))
    return results


class _LLMSession:
    """Builds the LLM client on first use and remembers when the provider is unreachable."""

    def __init__(self, cfg: AppConfig, secrets: Secrets, client: BaseLLMClient | None) -> None:
        self._cfg, self._secrets, self.client = cfg, secrets, client
        self._owned = False
        self.unavailable: str | None = None

    def get(self) -> BaseLLMClient:
        if self.client is None:
            self.client = create_llm_client(self._cfg, self._secrets)  # refuses external providers unless allowed
            self._owned = True
        return self.client

    def describe(self) -> dict[str, Any]:
        if self.client is not None:
            return self.client.describe()
        llm = self._cfg.llm
        return {"provider": llm.provider, "model": llm.model, "mode": llm.mode,
                "redact_emails": llm.is_external and llm.redact_emails}

    def close(self) -> None:
        if self._owned and self.client is not None:
            self.client.close()


def run_circleback_ingest(
    cfg: AppConfig,
    secrets: Secrets,
    db_path: str | Path,
    *,
    payloads: Sequence[Any] | None = None,
    source: str = "file",
    meeting_ids: Sequence[str] = (),
    circleback: CirclebackClient | None = None,
    llm: BaseLLMClient | None = None,
    force: bool = False,
    now: datetime | None = None,
    wait: bool = False,
) -> IngestSummary:
    """Ingest meetings (poll, payloads or already-stored ids), reconcile pending members, refresh alerts."""
    if not cfg.circleback.enabled:
        raise CirclebackDisabledError("Circleback ingestion is disabled: set circleback.enabled: true.")
    acquired = _ingest_lock.acquire(timeout=LOCK_WAIT_SECONDS) if wait else _ingest_lock.acquire(blocking=False)
    if not acquired:
        raise IngestAlreadyRunning("A Circleback ingestion is already running; try again shortly.")
    try:
        return _run(cfg, secrets, db_path, payloads=payloads, source=source, meeting_ids=meeting_ids,
                    circleback=circleback, llm=llm, force=force, now=now or datetime.now(UTC))
    finally:
        _ingest_lock.release()


def _run(
    cfg: AppConfig,
    secrets: Secrets,
    db_path: str | Path,
    *,
    payloads: Sequence[Any] | None,
    source: str,
    meeting_ids: Sequence[str],
    circleback: CirclebackClient | None,
    llm: BaseLLMClient | None,
    force: bool,
    now: datetime,
) -> IngestSummary:
    today = _today(cfg, now)
    if payloads is not None:
        kind = source
    elif meeting_ids:
        kind = "webhook"
    elif cfg.circleback.mode == "api_poll":
        kind = "api_poll"
    else:
        kind = "pending"
    with db.session(db_path) as conn:
        run_id = db.start_run(conn, RUN_TYPE, today.isoformat(), db.utc_now_iso())
    summary = IngestSummary(run_id=run_id, source=kind)
    session = _LLMSession(cfg, secrets, llm)
    owns_circleback = False
    try:
        targets = list(meeting_ids)
        if payloads is not None:
            for result in store_payloads(cfg, db_path, payloads, source=kind, now=now):
                summary.count_store(result.status)
                if result.status != "ignored":
                    targets.append(result.meeting_id)
        elif kind == "api_poll":
            if circleback is None:
                key = secrets.circleback_api_key.get_secret_value() if secrets.circleback_api_key else None
                circleback, owns_circleback = CirclebackClient(key), True
            targets += _poll(cfg, db_path, circleback, summary, now=now, force=force)

        since_day = (today - timedelta(days=cfg.circleback.lookback_days)).isoformat()
        with db.session(db_path) as conn:
            recent = [m["meeting_id"] for m in reversed(db.list_meetings(conn, since_date=since_day))]
        # Extractions stored before the mention check (or under an older version of it) get it now, without the LLM.
        with db.session(db_path) as conn, db.transaction(conn):
            recheck = rc.recheck_mentions(conn, now=_stamp(now))
        summary.unmentioned_item_ids += recheck.items_left_out
        touched: set[str] = set(recheck.snapshot_dates)
        for meeting_id in dict.fromkeys([*targets, *recent]):
            _reconcile_meeting(cfg, db_path, meeting_id, session, summary, force=force, touched=touched)

        with db.session(db_path) as conn:
            dates = touched | {r["snapshot_date"] for r in db.list_reconciliations(conn, since_date=since_day)}
        for snapshot_date in sorted(dates):
            with db.session(db_path) as conn, db.transaction(conn):
                summary.alerts += rc.refresh_standup_alerts(conn, cfg, snapshot_date, now=_stamp(now))
        summary.alert_dates = sorted(dates)
        summary.llm = session.describe()
        if session.unavailable:
            summary.status = "failed"
            summary.error = f"LLM unavailable: {session.unavailable}"
        with db.session(db_path) as conn:
            db.finish_run(conn, run_id, status=summary.status, finished_at=db.utc_now_iso(),
                          summary=summary.to_dict(), error=summary.error)
    except Exception as exc:
        with db.session(db_path) as conn:
            db.finish_run(conn, run_id, status="failed", finished_at=db.utc_now_iso(),
                          summary=summary.to_dict(), error=f"{type(exc).__name__}: {exc}")
        logger.error("Circleback ingestion failed: %s", exc)
        raise
    finally:
        session.close()
        if owns_circleback and circleback is not None:
            circleback.close()
    logger.info(
        "Circleback ingestion (%s): %d new, %d updated, %d unchanged meeting(s); %d member(s) reconciled, "
        "%d failed, %d up to date; %d listed item(s) left out as never referred to; %d standup alert(s)",
        kind, summary.meetings_new, summary.meetings_updated, summary.meetings_unchanged,
        summary.members_reconciled, summary.members_failed, summary.members_up_to_date,
        summary.unmentioned_item_ids, summary.alerts,
    )
    skipped = summary.skipped_reasons()
    if skipped:
        logger.warning("Circleback meetings not reconciled: %s. The Standups tab lists each meeting and why.",
                       "; ".join(skipped))
    return summary


def _poll(
    cfg: AppConfig, db_path: str | Path, client: CirclebackClient, summary: IngestSummary, *,
    now: datetime, force: bool,
) -> list[str]:
    since = now - timedelta(days=cfg.circleback.lookback_days)
    result = client.fetch_recent_meetings(since=since, name_filter=cfg.circleback.meeting_name_filter)
    summary.pages, summary.truncated, summary.meetings_fetched = result.pages, result.truncated, result.seen
    summary.meetings_ignored += result.too_old + result.name_mismatch
    entries = [(str(e.get("id") or e.get("meetingId")), e) for e in result.meetings]
    with db.session(db_path) as conn:
        known = db.meeting_versions(conn, [mid for mid, _ in entries])
    targets = []
    for meeting_id, entry in entries:
        remote = parse_timestamp(entry.get("updatedAt"))
        stored = known.get(meeting_id)
        if (stored and not force and remote is not None
                and stored["remote_updated_at"] == remote.isoformat(timespec="seconds")):
            summary.meetings_unchanged += 1
            targets.append(meeting_id)
            continue
        # The list already carries notes and attendees; fetch the meeting only when its notes are missing.
        detail = None if entry.get("notes") else client.get_meeting(meeting_id)
        payload = {**entry, **(detail or {})}
        if "transcript" not in payload:
            transcript = client.get_transcript(meeting_id)
            if transcript is not None:
                payload["transcript"] = transcript
        meeting = parse_meeting(payload, source="api_poll", tz=cfg.tz, today=_today(cfg, now))
        with db.session(db_path) as conn, db.transaction(conn):
            status = db.upsert_meeting(conn, meeting.to_row(), now=_stamp(now))
        summary.count_store(status)
        targets.append(meeting_id)
    return targets


def _reconcile_meeting(
    cfg: AppConfig,
    db_path: str | Path,
    meeting_id: str,
    session: _LLMSession,
    summary: IngestSummary,
    *,
    force: bool,
    touched: set[str],
) -> None:
    with db.session(db_path) as conn:
        meeting = db.get_meeting(conn, meeting_id)
        if meeting is None:
            return
        diagnosis = rc.diagnose_meeting(conn, cfg, meeting)
        snapshot = diagnosis.snapshot_date
        if snapshot is None:
            summary.meetings_without_snapshot.append(meeting_id)
            return
        items = db.list_work_items(conn, snapshot)
        previous = db.reconciliation_state(conn, meeting_id)

    participants, matcher = diagnosis.participants, diagnosis.matcher
    assert matcher is not None
    listed = summary.unmatched_participants
    for label in participants.unmatched:
        if label not in listed and len(listed) < MAX_LISTED_PARTICIPANTS:
            listed.append(label)
    if diagnosis.reason == rc.NO_CONTENT:
        summary.meetings_without_content.append(meeting_id)
        return
    if diagnosis.reason is not None:
        summary.meetings_without_members.append(meeting_id)
        return
    summary.meetings_reconciled += 1
    items_by_owner: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in items:
        if item["assigned_to_email"]:
            items_by_owner[item["assigned_to_email"]].append(item)
    llm_info = session.describe()
    text = mentions.MeetingText.from_meeting(meeting)

    for email, match in sorted(participants.members.items()):
        prior = previous.get(email)
        if (not force and prior and prior["status"] == "success"
                and prior["meeting_sha256"] == meeting["content_sha256"]):
            summary.members_up_to_date += 1
            continue
        mine = items_by_owner.get(email, [])
        if session.unavailable:
            outcome = rc.ExtractionOutcome("failed", 0, error=f"LLM unavailable: {session.unavailable}")
        else:
            prompt = rc.build_user_prompt(meeting, match, mine, participants.speaker_labels.get(email, set()))
            redactor = EmailRedactor([email, *(e for e in sorted(matcher.entries) if e != email)])
            try:
                outcome = rc.extract_standup(
                    session.get(), prompt, active_ids=[i["work_item_id"] for i in mine], redactor=redactor
                )
                rc.apply_mention_check(outcome, {i["work_item_id"]: i["title"] for i in mine}, text, match.display_name)
            except LLMUnavailableError as exc:
                session.unavailable = str(exc)
                outcome = rc.ExtractionOutcome("failed", 1, error=f"LLM unavailable: {exc}")
            llm_info = session.describe()
        extraction = outcome.extraction
        row = {
            "meeting_id": meeting_id,
            "member_email": email,
            "meeting_date": meeting["meeting_date"],
            "snapshot_date": snapshot,
            "match_method": match.method,
            "matched_items": [m.model_dump() for m in extraction.matched_items] if extraction else [],
            "unplanned_work": extraction.unplanned_work if extraction else [],
            "blockers": extraction.blockers if extraction else [],
            "off_board_ratio": extraction.off_board_ratio if extraction else None,
            "dropped_item_ids": outcome.dropped_item_ids,
            "unmentioned_item_ids": outcome.unmentioned_item_ids,
            "mention_check": mentions.MENTION_CHECK_VERSION,
            "llm_provider": llm_info["provider"],
            "llm_model": llm_info["model"],
            "llm_mode": llm_info["mode"],
            "attempts": outcome.attempts,
            "status": outcome.status,
            "error": outcome.error,
            "meeting_sha256": meeting["content_sha256"],
        }
        with db.session(db_path) as conn, db.transaction(conn):
            db.save_reconciliation(conn, row, now=db.utc_now_iso())
        touched.add(snapshot)
        if outcome.status == "success":
            summary.members_reconciled += 1
            summary.dropped_item_ids += len(outcome.dropped_item_ids)
            summary.unmentioned_item_ids += len(outcome.unmentioned_item_ids)
        else:
            summary.members_failed += 1
            logger.warning("Standup reconciliation failed for meeting %s, one member: %s", meeting_id, outcome.error)
