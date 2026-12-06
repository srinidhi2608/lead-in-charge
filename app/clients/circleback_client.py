"""Circleback client: meeting polling over the REST API, webhook signature checks and payload parsing.

What the code relies on (checked against Circleback's public API reference in Dec 2026; see PLAN.md):

* REST base ``https://circleback.ai/api``, API key sent as ``Authorization: Bearer cb_…``.
* ``GET /meetings`` returns one page of meetings (a bare JSON array that already carries
  ``notes`` and ``attendees``). The next page is the RFC 8288 ``Link: <…>; rel="next"`` URL,
  followed unmodified (its cursor is opaque).
* Single-meeting resources use the singular path: ``GET /meeting/{id}/transcript`` (a 400 or 404
  means the meeting has no transcript) and ``GET /meeting/{id}``.
* Rate limits are per Circleback account. ``429`` + ``Retry-After`` is retried by
  ``request_with_retry``; ``RateLimit-Remaining: 0`` (or the ``X-`` variant) pauses until
  ``RateLimit-Reset``.
* Webhook deliveries carry ``X-Signature``: the bare lowercase hex HMAC-SHA256 of the raw request
  body, keyed with the automation's signing secret. No timestamp, no prefix.

Every payload field name lives in :func:`parse_meeting`, so a schema change is a one-function fix.
All HTTP goes through an injectable ``httpx.Client`` that trusts ``default_ssl_context()``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import ssl
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import quote, urljoin, urlsplit
from zoneinfo import ZoneInfo

import httpx

from app.clients._http import request_with_retry
from app.clients.tls import default_ssl_context, is_tls_verification_error, tls_failure_hint

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://circleback.ai/api"
SIGNATURE_HEADER = "X-Signature"
MAX_RATE_LIMIT_WAIT_SECONDS = 60.0
MAX_WEBHOOK_BODY_BYTES = 5 * 1024 * 1024

# parse_meeting() field mapping: the documented name first, tolerated fallbacks after it.
_ID_KEYS = ("id", "meetingId")
_NAME_KEYS = ("name", "title")
_START_KEYS = ("createdAt", "startedAt", "startTime", "date")
_UPDATED_KEYS = ("updatedAt",)
_LIST_KEYS = ("meetings", "data", "items", "results")
_DETAIL_KEYS = ("notes", "actionItems", "transcript")


class CirclebackError(Exception):
    """Base error for Circleback calls. Messages never contain the API key."""


class CirclebackConfigurationError(CirclebackError):
    """Local misconfiguration, e.g. ``CIRCLEBACK_API_KEY`` not set."""


class CirclebackAuthError(CirclebackError):
    """The API key was rejected (401/403)."""


class CirclebackApiError(CirclebackError):
    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class CirclebackTLSError(CirclebackApiError):
    """The TLS certificate chain could not be verified (typically corporate HTTPS inspection)."""


class CirclebackPayloadError(CirclebackError, ValueError):
    """A meeting payload is missing required fields or is not a JSON object."""


# =========================================================================== webhook signatures


def compute_signature(secret: str, raw_body: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()


def verify_signature(secret: str | None, raw_body: bytes, signature: str | None) -> bool:
    """Constant-time check of ``X-Signature`` against HMAC-SHA256(secret, raw body)."""
    if not secret or not signature:
        return False
    candidate = signature.strip().lower()
    if candidate.startswith("sha256="):  # tolerated, though Circleback sends the bare digest
        candidate = candidate[len("sha256="):]
    if not candidate.isascii():
        return False
    return hmac.compare_digest(compute_signature(secret, raw_body), candidate)


# =========================================================================== payload parsing


def parse_timestamp(raw: Any) -> datetime | None:
    """ISO-8601 (``Z`` or offset; naive is taken as UTC) or epoch seconds/milliseconds → aware UTC."""
    if raw is None or raw == "" or isinstance(raw, bool):
        return None
    if isinstance(raw, int | float):
        seconds = raw / 1000 if raw > 1e11 else raw
        try:
            return datetime.fromtimestamp(seconds, UTC)
        except (OverflowError, OSError, ValueError):
            return None
    try:
        dt = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).astimezone(UTC)


def _first(payload: Mapping[str, Any], keys: Iterable[str]) -> Any:
    for key in keys:
        value = payload.get(key)
        if value not in (None, ""):
            return value
    return None


def _clean(value: Any) -> str | None:
    if value is None:
        return None
    text = " ".join(str(value).split())
    return text or None


def _email(value: Any) -> str | None:
    text = _clean(value)
    return text.lower() if text and "@" in text else None


def _person(value: Any) -> tuple[str | None, str | None]:
    """``(name, email)`` from ``{"name", "email"}`` objects or a bare string."""
    if isinstance(value, Mapping):
        return _clean(_first(value, ("name", "displayName", "fullName"))), _email(value.get("email"))
    text = _clean(value)
    if text and "@" in text and " " not in text:
        return None, text.lower()
    return text, None


def _notes_text(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, Mapping):
        return str(_first(raw, ("markdown", "text", "content")) or "").strip()
    if isinstance(raw, list):
        return "\n".join(str(part) for part in raw if part).strip()
    return str(raw).strip()


def _transcript(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, str):
        return [{"speaker": None, "text": raw.strip(), "timestamp": None}] if raw.strip() else []
    if isinstance(raw, Mapping):  # e.g. the transcript endpoint wrapping its segments
        raw = _first(raw, ("transcript", "segments", "items")) or []
    segments = []
    for seg in raw if isinstance(raw, list) else []:
        if not isinstance(seg, Mapping):
            continue
        text = str(_first(seg, ("text", "content")) or "").strip()
        if not text:
            continue
        speaker = _first(seg, ("speaker", "speakerName", "name"))
        if isinstance(speaker, Mapping):
            speaker = _first(speaker, ("name", "displayName", "email"))
        stamp = _first(seg, ("timestamp", "start", "startTime"))
        segments.append({
            "speaker": _clean(speaker),
            "text": text,
            "timestamp": stamp if isinstance(stamp, int | float) and not isinstance(stamp, bool) else None,
        })
    return segments


@dataclass
class CirclebackMeeting:
    meeting_id: str
    name: str
    started_at: str | None  # ISO UTC
    meeting_date: str  # ISO date in the lead's time zone
    source: str  # 'api_poll' | 'webhook' | 'file'
    remote_updated_at: str | None = None
    url: str | None = None
    attendees: list[dict[str, Any]] = field(default_factory=list)  # {name, email}
    notes: str = ""
    action_items: list[dict[str, Any]] = field(default_factory=list)  # {title, assignee_name, assignee_email}
    transcript: list[dict[str, Any]] = field(default_factory=list)  # {speaker, text, timestamp}
    has_details: bool = False  # notes / action items / transcript were present in the payload

    @property
    def content_sha256(self) -> str:
        content = {
            "name": self.name, "started_at": self.started_at, "attendees": self.attendees,
            "notes": self.notes, "action_items": self.action_items, "transcript": self.transcript,
        }
        return hashlib.sha256(json.dumps(content, sort_keys=True).encode("utf-8")).hexdigest()

    def to_row(self) -> dict[str, Any]:
        row = asdict(self)
        row.pop("has_details")
        row["content_sha256"] = self.content_sha256
        return row


def parse_meeting(
    payload: Any, *, source: str, tz: ZoneInfo, today: date | None = None
) -> CirclebackMeeting:
    """Map a Circleback meeting object (REST or webhook) onto :class:`CirclebackMeeting`."""
    if not isinstance(payload, Mapping):
        raise CirclebackPayloadError("Circleback meeting payload must be a JSON object")
    raw_id = _first(payload, _ID_KEYS)
    if raw_id is None or isinstance(raw_id, bool | Mapping | list):
        raise CirclebackPayloadError("Circleback meeting payload has no 'id'")
    started = parse_timestamp(_first(payload, _START_KEYS))
    updated = parse_timestamp(_first(payload, _UPDATED_KEYS))
    local_day = started.astimezone(tz).date() if started else (today or datetime.now(tz).date())

    attendees, seen = [], set()
    for entry in payload.get("attendees") or []:
        name, email = _person(entry)
        key = email or (name or "").casefold()
        if key and key not in seen:
            seen.add(key)
            attendees.append({"name": name, "email": email})

    actions = []
    for entry in payload.get("actionItems") or []:
        if isinstance(entry, Mapping):
            title = _clean(_first(entry, ("title", "text", "description")))
            assignee_name, assignee_email = _person(entry.get("assignee"))
        else:
            title, assignee_name, assignee_email = _clean(entry), None, None
        if title:
            actions.append({"title": title, "assignee_name": assignee_name, "assignee_email": assignee_email})

    url = payload.get("url")
    return CirclebackMeeting(
        meeting_id=str(raw_id).strip(),
        name=_clean(_first(payload, _NAME_KEYS)) or "",
        started_at=started.isoformat(timespec="seconds") if started else None,
        meeting_date=local_day.isoformat(),
        source=source,
        remote_updated_at=updated.isoformat(timespec="seconds") if updated else None,
        url=url if isinstance(url, str) and url.startswith("https://") else None,
        attendees=attendees,
        notes=_notes_text(payload.get("notes")),
        action_items=actions,
        transcript=_transcript(payload.get("transcript")),
        has_details=any(key in payload for key in _DETAIL_KEYS),
    )


def name_matches(name: str, name_filter: str) -> bool:
    """Case-insensitive substring match; an empty filter matches every meeting."""
    return not name_filter or name_filter.casefold() in (name or "").casefold()


# =========================================================================== REST client


@dataclass
class PollResult:
    meetings: list[dict[str, Any]]  # raw list entries that passed the lookback and name filters
    pages: int = 0
    seen: int = 0
    too_old: int = 0
    name_mismatch: int = 0
    truncated: bool = False


def _meeting_list(data: Any) -> list[Any]:
    if isinstance(data, list):
        return data
    if isinstance(data, Mapping):
        for key in _LIST_KEYS:
            if isinstance(data.get(key), list):
                return data[key]
    raise CirclebackApiError("Unexpected Circleback response shape (expected a list of meetings)")


class CirclebackClient:
    def __init__(
        self,
        api_key: str | None,
        *,
        base_url: str = DEFAULT_BASE_URL,
        http_client: httpx.Client | None = None,
        ssl_context: ssl.SSLContext | None = None,
        timeout: float = 30.0,
        max_attempts: int = 3,
        max_pages: int = 50,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not api_key:
            raise CirclebackConfigurationError(
                "CIRCLEBACK_API_KEY is not set. Create an API key in Circleback and add it to .env."
            )
        self._owns_client = http_client is None
        self._http = http_client or httpx.Client(timeout=timeout, verify=ssl_context or default_ssl_context())
        self._headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
        self.base_url = base_url.rstrip("/")
        self._origin = self._origin_of(self.base_url)
        self._max_attempts = max_attempts
        self._max_pages = max_pages
        self._sleep = sleep
        self._clock = clock
        self._resume_at: float | None = None

    # ------------------------------------------------------------------ lifecycle

    def close(self) -> None:
        if self._owns_client:
            self._http.close()

    def __enter__(self) -> CirclebackClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------ transport

    @staticmethod
    def _origin_of(url: str) -> tuple[str, str]:
        parts = urlsplit(url)
        return parts.scheme.lower(), (parts.netloc or "").lower()

    def _note_rate_limit(self, response: httpx.Response) -> None:
        headers = response.headers
        remaining = headers.get("RateLimit-Remaining", headers.get("X-RateLimit-Remaining"))
        reset = headers.get("RateLimit-Reset", headers.get("X-RateLimit-Reset"))
        if remaining is None or reset is None:
            return
        try:
            if int(float(remaining)) > 0:
                return
            value = float(reset)
        except ValueError:
            return
        now = self._clock()
        if value > 1e12:  # epoch milliseconds
            value /= 1000
        wait = value - now if value > 1e9 else value  # epoch seconds, else delta-seconds
        self._resume_at = now + max(0.0, min(wait, MAX_RATE_LIMIT_WAIT_SECONDS))

    def _wait_for_rate_limit(self) -> None:
        if self._resume_at is None:
            return
        wait = self._resume_at - self._clock()
        self._resume_at = None
        if wait > 0:
            logger.info("Circleback rate limit reached; waiting %.1fs for the window to reset", wait)
            self._sleep(wait)

    def _get(self, url: str) -> httpx.Response:
        # The bearer token must never follow a pagination link to another host.
        if self._origin_of(url) != self._origin:
            raise CirclebackApiError(f"Refusing to call a non-Circleback URL: {urlsplit(url).netloc}")
        self._wait_for_rate_limit()
        try:
            response = request_with_retry(
                self._http, "GET", url, headers=self._headers, max_attempts=self._max_attempts, sleep=self._sleep
            )
        except httpx.HTTPError as exc:
            if is_tls_verification_error(exc):
                raise CirclebackTLSError(tls_failure_hint(urlsplit(url).hostname or url, exc)) from exc
            raise CirclebackApiError(f"Could not reach Circleback ({type(exc).__name__}): {exc}") from exc
        self._note_rate_limit(response)
        if response.status_code in (401, 403):
            raise CirclebackAuthError(
                f"Circleback rejected the API key (HTTP {response.status_code}). Check CIRCLEBACK_API_KEY."
            )
        return response

    def _json(self, response: httpx.Response) -> Any:
        if response.status_code >= 400:
            raise CirclebackApiError(
                f"Circleback GET {urlsplit(str(response.request.url)).path} failed with HTTP "
                f"{response.status_code}: {response.text[:300]}",
                status_code=response.status_code,
            )
        try:
            return response.json()
        except ValueError as exc:
            raise CirclebackApiError("Circleback returned a non-JSON response") from exc

    # ------------------------------------------------------------------ meetings

    def fetch_recent_meetings(self, *, since: datetime, name_filter: str = "") -> PollResult:
        """List entries created at or after ``since`` whose name matches ``name_filter``.

        Follows ``Link rel="next"`` until there is none, a newest-first page lies entirely before
        ``since``, or ``max_pages`` is reached (``truncated``). Entries are deduplicated by id.
        """
        result = PollResult(meetings=[])
        ids: set[str] = set()
        url: str | None = f"{self.base_url}/meetings"
        while url:
            response = self._get(url)
            entries = _meeting_list(self._json(response))
            result.pages += 1
            stamps = []
            for entry in entries:
                if not isinstance(entry, Mapping) or _first(entry, _ID_KEYS) is None:
                    continue
                meeting_id = str(_first(entry, _ID_KEYS))
                if meeting_id in ids:
                    continue
                ids.add(meeting_id)
                result.seen += 1
                created = parse_timestamp(_first(entry, _START_KEYS))
                if created is not None:
                    stamps.append(created)
                    if created < since:
                        result.too_old += 1
                        continue
                if not name_matches(_clean(_first(entry, _NAME_KEYS)) or "", name_filter):
                    result.name_mismatch += 1
                    continue
                result.meetings.append(dict(entry))
            next_link = response.links.get("next", {}).get("url")
            if not next_link:
                break
            newest_first = all(a >= b for a, b in zip(stamps, stamps[1:], strict=False))
            if stamps and newest_first and len(stamps) == len(entries) and max(stamps) < since:
                break  # every later page is older still
            if result.pages >= self._max_pages:
                result.truncated = True
                logger.warning("Stopped Circleback pagination after %d pages", result.pages)
                break
            url = urljoin(str(response.request.url), next_link)
        return result

    def get_meeting(self, meeting_id: str) -> dict[str, Any] | None:
        """The full meeting (notes, action items); ``None`` when it is gone or no longer shared.

        Circleback addresses one meeting as ``/meeting/{id}``; ``/meetings/{id}`` is tried once if that 404s.
        """
        quoted = quote(meeting_id, safe="")
        response = self._get(f"{self.base_url}/meeting/{quoted}")
        if response.status_code == 404:
            response = self._get(f"{self.base_url}/meetings/{quoted}")
        if response.status_code == 404:
            return None
        data = self._json(response)
        if isinstance(data, Mapping) and isinstance(data.get("meeting"), Mapping):
            data = data["meeting"]
        if not isinstance(data, Mapping):
            raise CirclebackApiError("Unexpected Circleback meeting response (expected an object)")
        return dict(data)

    def get_transcript(self, meeting_id: str) -> Any:
        """Best effort: the meeting's transcript, or ``None`` if unavailable (notes alone still work)."""
        try:
            response = self._get(f"{self.base_url}/meeting/{quote(meeting_id, safe='')}/transcript")
            if response.status_code in (400, 404):
                logger.info("Circleback has no transcript for meeting %s; using its notes", meeting_id)
                return None
            return self._json(response)
        except CirclebackAuthError:
            raise
        except CirclebackError as exc:
            logger.warning("Circleback transcript unavailable for meeting %s: %s", meeting_id, exc)
            return None
