"""Shared httpx retry helper: honours ``Retry-After`` on 429/503 and backs off on 5xx/transport errors.

TLS certificate verification failures are raised immediately (retrying cannot fix them).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from app.clients.tls import is_tls_verification_error

logger = logging.getLogger(__name__)

RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
MAX_RETRY_AFTER_SECONDS = 120.0


def parse_retry_after(value: str | None, *, now: datetime | None = None) -> float | None:
    """Parse ``Retry-After`` as delta-seconds or an HTTP-date; ``None`` if absent/invalid."""
    if not value:
        return None
    value = value.strip()
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        seconds = (when - (now or datetime.now(UTC))).total_seconds()
    return max(0.0, min(seconds, MAX_RETRY_AFTER_SECONDS))


def request_with_retry(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    max_attempts: int = 3,
    backoff_base: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
    **kwargs: Any,
) -> httpx.Response:
    """Send a request, retrying transient failures. Returns the final response (any status)."""
    attempt = 0
    while True:
        attempt += 1
        try:
            response = client.request(method, url, **kwargs)
        except httpx.TransportError as exc:
            # Certificate verification failures are configuration problems, never transient.
            if attempt >= max_attempts or is_tls_verification_error(exc):
                raise
            delay = backoff_base * (2 ** (attempt - 1))
            logger.warning("Transport error on %s %s (%s); retrying in %.1fs", method, _safe(url), exc, delay)
            sleep(delay)
            continue
        if response.status_code not in RETRYABLE_STATUS or attempt >= max_attempts:
            return response
        delay = parse_retry_after(response.headers.get("Retry-After"))
        if delay is None:
            delay = backoff_base * (2 ** (attempt - 1))
        logger.warning(
            "HTTP %s on %s %s; retry %d/%d in %.1fs",
            response.status_code, method, _safe(url), attempt, max_attempts - 1, delay,
        )
        sleep(delay)


def _safe(url: str) -> str:
    """Strip query strings from logged URLs (they can carry tokens for some APIs)."""
    return url.split("?", 1)[0]
