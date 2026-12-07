"""Microsoft Graph (Outlook) client for transparent check-ins: drafts by default, sends only with a permit.

Safety model (CLAUDE.md guardrail 4):

* ``sendMail`` needs a :class:`SendPermit`. Only :func:`issue_send_permit` can create one, and it
  does so only when all three locks hold: ``leave_mode.enabled``, ``leave_mode.auto_send_outlook``
  and today (in ``lead.timezone``) inside ``[start_date, end_date]``.
* :meth:`GraphClient.send_mail` re-checks the same three locks against its *own* configuration
  and clock, and that the permit is for this recipient and today. A stale or forged permit fails.
* Every message the client writes (draft or send) must carry the fixed subject prefix, the
  automated-message disclosure and the acting backup in CC; anything else is refused.

Auth: a delegated ``GRAPH_ACCESS_TOKEN`` (mailbox ``/me``) or app-only client credentials
(``GRAPH_TENANT_ID`` / ``GRAPH_CLIENT_ID`` / ``GRAPH_CLIENT_SECRET``, mailbox
``/users/{sender}``). Tokens and secrets never appear in logs or error messages. All HTTP goes
through an injectable ``httpx.Client`` that trusts ``default_ssl_context()``.
"""

from __future__ import annotations

import logging
import ssl
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, tzinfo
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from app.clients._http import request_with_retry
from app.clients.tls import (
    default_ssl_context,
    is_tls_verification_error,
    tls_failure_hint,
)
from app.config import AppConfig, GraphConfig, LeaveModeConfig, Secrets

logger = logging.getLogger(__name__)

# Code constants on purpose: neither is configurable (no YAML key can change them).
SUBJECT_PREFIX = "[Automated Delivery Check-in | Lead OOO]"
AUTOMATED_DISCLOSURE = "This is an automated message from the Delivery Governance Engine."
AUTOMATION_HEADER = ("X-Delivery-Governance", "automated-check-in")
GRAPH_SCOPE = "https://graph.microsoft.com/.default"
TOKEN_REFRESH_MARGIN_SECONDS = 120


class GraphError(Exception):
    """Base class for Microsoft Graph failures (messages never contain tokens or secrets)."""


class GraphConfigurationError(GraphError):
    """Graph is enabled but its credentials are missing or incomplete."""


class GraphAuthError(GraphError):
    """Token acquisition failed, or Graph refused the request (401/403)."""


class GraphApiError(GraphError):
    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class GraphTLSError(GraphApiError):
    """HTTPS certificate verification failed (corporate proxy / antivirus inspection)."""


class SendBlockedError(GraphError):
    """A send was attempted without every lock holding, or with an invalid permit or message."""


# =========================================================================== locks and permits


@dataclass(frozen=True)
class LockState:
    """The three send locks, evaluated for one day in the lead's time zone."""

    today: date
    leave_enabled: bool
    auto_send: bool
    in_window: bool
    start_date: date | None
    end_date: date | None

    @property
    def all_hold(self) -> bool:
        return self.leave_enabled and self.auto_send and self.in_window

    def blocking_reasons(self) -> list[str]:
        reasons = []
        if not self.leave_enabled:
            reasons.append("lead_governance.leave_mode.enabled is false")
        if not self.auto_send:
            reasons.append("lead_governance.leave_mode.auto_send_outlook is false")
        if not self.in_window:
            window = f"{self.start_date} → {self.end_date}" if self.start_date and self.end_date else "not set"
            reasons.append(f"today ({self.today}) is outside the leave window ({window})")
        return reasons


def send_locks(leave: LeaveModeConfig, today: date) -> LockState:
    """Evaluate the locks from the settings alone. Does not trust the config validators."""
    in_window = bool(
        leave.start_date is not None and leave.end_date is not None and leave.start_date <= today <= leave.end_date
    )
    return LockState(
        today=today,
        leave_enabled=leave.enabled is True,
        auto_send=leave.auto_send_outlook is True,
        in_window=in_window,
        start_date=leave.start_date,
        end_date=leave.end_date,
    )


_PERMIT_TOKEN = object()  # module-private: only issue_send_permit() can construct a SendPermit


class SendPermit:
    """Proof that the three locks held for ``recipient`` on ``day``. Create with :func:`issue_send_permit`."""

    __slots__ = ("backup", "day", "recipient")

    def __init__(self, _token: object, *, recipient: str, day: date, backup: str) -> None:
        if _token is not _PERMIT_TOKEN:
            raise SendBlockedError("A SendPermit can only be issued by issue_send_permit() after the lock check")
        object.__setattr__(self, "recipient", recipient)
        object.__setattr__(self, "day", day)
        object.__setattr__(self, "backup", backup)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("SendPermit is immutable")

    def __repr__(self) -> str:
        return f"SendPermit(day={self.day})"


def issue_send_permit(leave: LeaveModeConfig, today: date, recipient: str) -> SendPermit:
    """The dual-lock check. Raises :class:`SendBlockedError` unless every lock holds."""
    locks = send_locks(leave, today)
    if not locks.all_hold:
        raise SendBlockedError("Sending is blocked: " + "; ".join(locks.blocking_reasons()))
    if not leave.acting_backup_email:
        raise SendBlockedError("Sending is blocked: leave_mode.acting_backup_email is not set")
    return SendPermit(_PERMIT_TOKEN, recipient=recipient.strip().lower(), day=today,
                      backup=leave.acting_backup_email.lower())


# =========================================================================== messages


@dataclass(frozen=True)
class OutgoingMessage:
    """A plain-text check-in. Plain text keeps ADO titles from ever being rendered as markup."""

    to: str
    subject: str
    body: str
    cc: tuple[str, ...] = ()
    reply_to: tuple[str, ...] = ()

    def check_transparency(self, backup: str | None) -> None:
        """Refuse any message without the prefix, the disclosure and the acting backup in CC."""
        if not self.subject.startswith(SUBJECT_PREFIX):
            raise SendBlockedError(f"Refusing a message whose subject does not start with {SUBJECT_PREFIX!r}")
        if AUTOMATED_DISCLOSURE not in self.body:
            raise SendBlockedError("Refusing a message without the automated-message disclosure")
        if not backup or backup.lower() not in {c.lower() for c in self.cc}:
            raise SendBlockedError("Refusing a message that does not CC leave_mode.acting_backup_email")

    def to_graph(self) -> dict[str, Any]:
        def people(addresses: Sequence[str]) -> list[dict[str, Any]]:
            return [{"emailAddress": {"address": a}} for a in addresses]

        payload: dict[str, Any] = {
            "subject": self.subject,
            "body": {"contentType": "Text", "content": self.body},
            "toRecipients": people([self.to]),
            "ccRecipients": people(self.cc),
            "internetMessageHeaders": [{"name": AUTOMATION_HEADER[0], "value": AUTOMATION_HEADER[1]}],
        }
        if self.reply_to:
            payload["replyTo"] = people(self.reply_to)
        return payload


# =========================================================================== client


@dataclass
class _Token:
    value: str
    expires_at: float = field(default=float("inf"))


def _graph_error_text(response: httpx.Response) -> str:
    """Graph's ``{"error": {"code", "message"}}`` (or the OAuth error code), trimmed. Never the request."""
    try:
        data = response.json()
    except ValueError:
        return response.text[:200]
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):
            return f"{err.get('code', '')}: {str(err.get('message', ''))[:300]}".strip(": ")
        if isinstance(err, str):  # OAuth token endpoint
            description = str(data.get("error_description", "")).splitlines()[0:1]
            return f"{err}: {description[0][:300]}" if description else err
    return response.text[:200]


class GraphClient:
    """Creates Outlook drafts and (with a :class:`SendPermit`) sends mail from one mailbox."""

    def __init__(
        self,
        graph: GraphConfig,
        leave: LeaveModeConfig,
        *,
        tz: tzinfo,
        sender_mailbox: str,
        tenant_id: str | None = None,
        client_id: str | None = None,
        client_secret: str | None = None,
        access_token: str | None = None,
        http_client: httpx.Client | None = None,
        ssl_context: ssl.SSLContext | None = None,
        timeout: float = 30.0,
        max_attempts: int = 3,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if access_token:
            self.auth_mode = "delegated"
            self._token: _Token | None = _Token(access_token)
        elif tenant_id and client_id and client_secret:
            self.auth_mode = "app"
            self._token = None
        else:
            raise GraphConfigurationError(
                "Microsoft Graph credentials are incomplete: set GRAPH_ACCESS_TOKEN, or all of "
                "GRAPH_TENANT_ID, GRAPH_CLIENT_ID and GRAPH_CLIENT_SECRET in .env."
            )
        self._cfg = graph
        self._leave = leave
        self._tz = tz
        self._tenant_id, self._client_id, self._client_secret = tenant_id, client_id, client_secret
        self.sender_mailbox = sender_mailbox.lower()
        self.mailbox_path = "/me" if self.auth_mode == "delegated" else f"/users/{quote(self.sender_mailbox, safe='@')}"
        self._owns_client = http_client is None
        self._http = http_client or httpx.Client(timeout=timeout, verify=ssl_context or default_ssl_context())
        self._max_attempts = max_attempts
        self._sleep = sleep
        self._clock = clock
        self._now = now

    # ------------------------------------------------------------------ lifecycle

    def close(self) -> None:
        if self._owns_client:
            self._http.close()

    def __enter__(self) -> GraphClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def describe(self) -> dict[str, Any]:
        return {"auth_mode": self.auth_mode, "mailbox": "me" if self.auth_mode == "delegated" else self.sender_mailbox}

    # ------------------------------------------------------------------ transport

    def _send(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        try:
            return request_with_retry(
                self._http, method, url, max_attempts=self._max_attempts, sleep=self._sleep, **kwargs
            )
        except httpx.HTTPError as exc:
            host = urlsplit(url).hostname or url
            if is_tls_verification_error(exc):
                raise GraphTLSError(tls_failure_hint(host, exc)) from exc
            raise GraphApiError(f"Could not reach {host} ({type(exc).__name__}): {exc}") from exc

    def _access_token(self) -> str:
        if self._token is not None and self._token.expires_at - TOKEN_REFRESH_MARGIN_SECONDS > self._clock():
            return self._token.value
        if self.auth_mode == "delegated":
            raise GraphAuthError("GRAPH_ACCESS_TOKEN has expired; set a fresh token in .env")
        url = f"{self._cfg.authority}/{quote(self._tenant_id or '', safe='')}/oauth2/v2.0/token"
        response = self._send("POST", url, data={
            "grant_type": "client_credentials",
            "client_id": self._client_id,
            "client_secret": self._client_secret,
            "scope": GRAPH_SCOPE,
        })
        if response.status_code != 200:
            raise GraphAuthError(
                f"Microsoft identity platform refused the client credentials (HTTP {response.status_code}): "
                f"{_graph_error_text(response)}. Check GRAPH_TENANT_ID, GRAPH_CLIENT_ID and GRAPH_CLIENT_SECRET."
            )
        try:
            data = response.json()
            token = str(data["access_token"])
            lifetime = float(data.get("expires_in", 3600))
        except (ValueError, KeyError, TypeError) as exc:
            raise GraphAuthError("The token endpoint returned an unexpected response") from exc
        self._token = _Token(token, self._clock() + lifetime)
        return token

    def _graph(self, method: str, path: str, payload: dict[str, Any]) -> httpx.Response:
        token = self._access_token()
        response = self._send(
            method, f"{self._cfg.base_url}{self.mailbox_path}{path}", json=payload,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        if response.status_code in (401, 403):
            raise GraphAuthError(
                f"Microsoft Graph refused {path} (HTTP {response.status_code}): {_graph_error_text(response)}. "
                "Drafts need Mail.ReadWrite; sending needs Mail.Send on the sender mailbox."
            )
        if response.status_code >= 400:
            raise GraphApiError(
                f"Microsoft Graph {path} failed (HTTP {response.status_code}): {_graph_error_text(response)}",
                status_code=response.status_code,
            )
        return response

    # ------------------------------------------------------------------ mail

    def today(self) -> date:
        return self._now().astimezone(self._tz).date()

    def create_draft(self, message: OutgoingMessage) -> str:
        """Save the check-in in the sender mailbox's Drafts folder (never sent). Returns the message id."""
        message.check_transparency(self._leave.acting_backup_email)
        response = self._graph("POST", "/messages", message.to_graph())
        try:
            return str(response.json()["id"])
        except (ValueError, KeyError, TypeError) as exc:
            raise GraphApiError("Graph created the draft but returned no message id") from exc

    def send_mail(self, message: OutgoingMessage, permit: SendPermit) -> None:
        """Send through ``/sendMail``. Every lock is re-checked here, independently of the permit."""
        if not isinstance(permit, SendPermit):
            raise SendBlockedError("send_mail() requires a SendPermit from issue_send_permit()")
        today = self.today()
        locks = send_locks(self._leave, today)
        if not locks.all_hold:
            raise SendBlockedError("Sending is blocked: " + "; ".join(locks.blocking_reasons()))
        if permit.day != today:
            raise SendBlockedError(f"The SendPermit was issued for {permit.day}, not today ({today})")
        if permit.recipient != message.to.strip().lower():
            raise SendBlockedError("The SendPermit was issued for a different recipient")
        if permit.backup != (self._leave.acting_backup_email or "").lower():
            raise SendBlockedError("The SendPermit names a different acting backup")
        message.check_transparency(self._leave.acting_backup_email)
        self._graph("POST", "/sendMail", {"message": message.to_graph(),
                                          "saveToSentItems": self._cfg.save_to_sent_items})


# =========================================================================== factory


def graph_status(cfg: AppConfig, secrets: Secrets) -> dict[str, Any]:
    """Whether Outlook can be used, how it authenticates and which mailbox it writes to (no secrets)."""
    sender = cfg.graph.sender_mailbox or cfg.lead.email
    if secrets.graph_access_token is not None:
        auth_mode, mailbox = "delegated", "the signed-in user (/me)"
    elif secrets.graph_tenant_id and secrets.graph_client_id and secrets.graph_client_secret is not None:
        auth_mode, mailbox = "app", sender
    else:
        auth_mode, mailbox = None, sender
    if not cfg.graph.enabled:
        reason = "graph.enabled is false"
    elif auth_mode is None:
        reason = "GRAPH_ACCESS_TOKEN or GRAPH_TENANT_ID/GRAPH_CLIENT_ID/GRAPH_CLIENT_SECRET is not set"
    else:
        reason = None
    return {"enabled": cfg.graph.enabled, "usable": reason is None, "auth_mode": auth_mode, "mailbox": mailbox,
            "reason": reason}


def create_graph_client(
    cfg: AppConfig, secrets: Secrets, http_client: httpx.Client | None = None, **kwargs: Any
) -> GraphClient | None:
    """A client when ``graph.enabled`` and credentials are present; ``None`` means dry-run only."""
    if not graph_status(cfg, secrets)["usable"]:
        return None
    return GraphClient(
        cfg.graph,
        cfg.lead_governance.leave_mode,
        tz=cfg.tz,
        sender_mailbox=cfg.graph.sender_mailbox or cfg.lead.email,
        tenant_id=secrets.graph_tenant_id,
        client_id=secrets.graph_client_id,
        client_secret=secrets.graph_client_secret.get_secret_value() if secrets.graph_client_secret else None,
        access_token=secrets.graph_access_token.get_secret_value() if secrets.graph_access_token else None,
        http_client=http_client,
        **kwargs,
    )
