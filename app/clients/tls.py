"""TLS trust for outbound HTTPS: public CAs (certifi) plus optional extra corporate root CAs.

Corporate proxies, VPNs and antivirus "HTTPS scanning" re-sign TLS traffic with their own root
CA. The host OS trusts it, but the container's Python does not, which surfaces as
``CERTIFICATE_VERIFY_FAILED: self-signed certificate in certificate chain``.

Fix without disabling verification: drop the root CA (PEM or DER: ``.pem``/``.crt``/``.cer``)
into ``./certs/`` (mounted read-only at ``/app/certs``). Those CAs are *added* to the public
bundle, so verification stays on and normal sites keep working.
"""

from __future__ import annotations

import logging
import os
import re
import socket
import ssl
import tempfile
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import certifi

logger = logging.getLogger(__name__)

DEFAULT_EXTRA_CA_LOCATION = "certs"
CA_FILE_SUFFIXES = (".pem", ".crt", ".cer")
_PEM_MARKER = b"-----BEGIN CERTIFICATE-----"


class TLSConfigError(Exception):
    """An extra CA file exists but cannot be loaded (the app refuses to start)."""


def find_extra_ca_files(location: str | Path | None) -> list[Path]:
    """CA files at ``location`` (a file, or a directory of ``.pem``/``.crt``/``.cer``). Missing → []."""
    if not location:
        return []
    path = Path(location)
    if path.is_file():
        return [path]
    if path.is_dir():
        return sorted(p for p in path.iterdir() if p.is_file() and p.suffix.lower() in CA_FILE_SUFFIXES)
    return []


def _load_ca_file(ctx: ssl.SSLContext, path: Path) -> None:
    data = path.read_bytes()
    try:
        if _PEM_MARKER in data:
            ctx.load_verify_locations(cadata=data.decode("ascii", errors="strict"))
        else:  # Windows "DER encoded binary X.509 (.CER)" export
            ctx.load_verify_locations(cadata=data)
    except (ssl.SSLError, ValueError, UnicodeDecodeError) as exc:
        raise TLSConfigError(
            f"Could not load CA certificate {path.name}: {exc}. Use a PEM (Base-64) or DER X.509 "
            "certificate file; private keys and .pfx bundles are not supported."
        ) from exc


def build_ssl_context(extra_ca_location: str | Path | None = None) -> ssl.SSLContext:
    """certifi's public CAs + every CA file found at ``extra_ca_location``. Verification stays on."""
    ctx = ssl.create_default_context(cafile=certifi.where())
    for path in find_extra_ca_files(extra_ca_location):
        _load_ca_file(ctx, path)
    return ctx


@lru_cache(maxsize=8)
def _cached_context(resolved_location: str) -> ssl.SSLContext:
    files = find_extra_ca_files(resolved_location)
    ctx = build_ssl_context(resolved_location)
    if files:
        logger.info(
            "Trusting %d extra CA certificate file(s) from %s: %s",
            len(files), resolved_location, ", ".join(f.name for f in files),
        )
    return ctx


def extra_ca_location() -> str:
    return os.environ.get("EXTRA_CA_CERTS") or DEFAULT_EXTRA_CA_LOCATION


def default_ssl_context() -> ssl.SSLContext:
    """Process-wide SSL context for every outbound client (``EXTRA_CA_CERTS``, default ``./certs``)."""
    return _cached_context(str(Path(extra_ca_location()).resolve()))


# --------------------------------------------------------------------------- error helpers


def _walk(exc: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None and current not in chain:
        chain.append(current)
        current = current.__cause__ or current.__context__
    return chain


def is_tls_verification_error(exc: BaseException) -> bool:
    """True if ``exc`` (or its cause chain) is a certificate verification failure (never transient)."""
    return any(
        isinstance(e, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(e) for e in _walk(exc)
    )


def tls_failure_detail(exc: BaseException) -> str:
    for e in _walk(exc):
        if isinstance(e, ssl.SSLCertVerificationError) and e.verify_message:
            return e.verify_message
    match = re.search(r"certificate verify failed: ([^(]+)", str(exc))
    return match.group(1).strip() if match else "certificate verify failed"


def tls_failure_hint(host: str, exc: BaseException) -> str:
    return (
        f"TLS certificate verification failed for {host} ({tls_failure_detail(exc)}). A corporate proxy, VPN "
        "or antivirus is probably inspecting HTTPS and re-signing it with its own root CA. Export that root CA "
        "(PEM or DER), put it in ./certs/ and restart the app. Run `python -m app.cli check-tls` to see which "
        "certificate issuer is presented."
    )


# --------------------------------------------------------------------------- diagnostics


_NAME_ABBREVIATIONS = {
    "commonName": "CN",
    "organizationName": "O",
    "organizationalUnitName": "OU",
    "countryName": "C",
    "stateOrProvinceName": "ST",
    "localityName": "L",
}


def _format_name(name: Any) -> str:
    """Format the ``subject``/``issuer`` tuples returned by ``getpeercert()`` as ``CN=…, O=…``."""
    parts = [f"{_NAME_ABBREVIATIONS.get(key, key)}={value}" for rdn in name or () for key, value in rdn]
    return ", ".join(parts) or "?"


def describe_der_certificate(der: bytes) -> dict[str, str] | None:
    """Subject/issuer of a DER certificate (stdlib only; best effort for diagnostics)."""
    fd, tmp = tempfile.mkstemp(suffix=".pem")
    try:
        with os.fdopen(fd, "w", encoding="ascii") as fh:
            fh.write(ssl.DER_cert_to_PEM_cert(der))
        decoded = ssl._ssl._test_decode_cert(tmp)  # type: ignore[attr-defined]  # noqa: SLF001
    except Exception:  # noqa: BLE001 (diagnostic only)
        return None
    finally:
        Path(tmp).unlink(missing_ok=True)
    return {
        "subject": _format_name(decoded.get("subject")),
        "issuer": _format_name(decoded.get("issuer")),
        "not_after": str(decoded.get("notAfter", "?")),
    }


@dataclass
class TLSProbeResult:
    host: str
    port: int
    ok: bool
    detail: str
    presented_chain: list[dict[str, str]] = field(default_factory=list)


def probe_tls(
    host: str, port: int = 443, *, ctx: ssl.SSLContext | None = None, timeout: float = 10.0
) -> TLSProbeResult:
    """Verified handshake with the app's trust store; on failure, show what the network presented."""
    ctx = ctx or default_ssl_context()
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock, ctx.wrap_socket(
            sock, server_hostname=host
        ) as tls:
            cert = tls.getpeercert() or {}
            return TLSProbeResult(host, port, True, f"verified; issuer: {_format_name(cert.get('issuer'))}")
    except ssl.SSLCertVerificationError as exc:
        failure = exc.verify_message or str(exc)
    except (OSError, ssl.SSLError) as exc:
        return TLSProbeResult(host, port, False, f"connection failed: {exc}")

    insecure = ssl.create_default_context()
    insecure.check_hostname = False
    insecure.verify_mode = ssl.CERT_NONE  # diagnostic only: inspect, never exchange data
    chain: list[dict[str, str]] = []
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock, insecure.wrap_socket(
            sock, server_hostname=host
        ) as tls:
            if hasattr(tls, "get_unverified_chain"):  # Python 3.13+: full chain incl. the root CA
                ders = list(tls.get_unverified_chain())
            else:  # Python 3.12 (image): leaf only; its issuer names the intercepting CA
                ders = [tls.getpeercert(binary_form=True) or b""]
        chain = [d for d in (describe_der_certificate(der) for der in ders if der) if d]
    except (OSError, ssl.SSLError, AttributeError) as exc:
        logger.debug("Unverified TLS probe failed: %s", exc)
    return TLSProbeResult(host, port, False, f"verification failed: {failure}", chain)
