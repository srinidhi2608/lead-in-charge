"""Corporate HTTPS inspection support: extra root CAs are trusted, verification is never disabled,
and certificate failures surface as one actionable error (no futile retries)."""

from __future__ import annotations

import ssl
from pathlib import Path

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app import db
from app.clients.ado_client import AdoApiError, AdoClient, AdoTLSError
from app.clients.tls import (
    TLSConfigError,
    build_ssl_context,
    default_ssl_context,
    describe_der_certificate,
    find_extra_ca_files,
    is_tls_verification_error,
    tls_failure_detail,
)
from app.config import Secrets
from app.main import create_app
from app.services.sync_service import run_ado_sync

from .conftest import ADO_ORG_URL, FIXTURES, TEST_PAT

CA_PEM = FIXTURES / "tls" / "test-root-ca.pem"
TLS_ERROR_TEXT = (
    "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: self-signed certificate in certificate chain "
    "(_ssl.c:1011)"
)
TEAMS_URL = f"{ADO_ORG_URL}/_apis/projects/Payments%20Platform/teams"


def _ca_count(ctx: ssl.SSLContext) -> int:
    return ctx.cert_store_stats()["x509_ca"]


@pytest.fixture
def baseline_cas() -> int:
    return _ca_count(build_ssl_context(None))


@pytest.fixture
def certs_dir(tmp_path: Path) -> Path:
    d = tmp_path / "certs"
    d.mkdir()
    return d


# --------------------------------------------------------------------------- trust store


def test_extra_pem_and_der_cas_are_added_to_public_bundle(certs_dir: Path, baseline_cas: int) -> None:
    assert baseline_cas > 100  # certifi public roots are still present
    (certs_dir / "corp-root.pem").write_bytes(CA_PEM.read_bytes())
    der = ssl.PEM_cert_to_DER_cert(CA_PEM.read_text(encoding="ascii"))
    (certs_dir / "windows-export.cer").write_bytes(der)  # same CA as DER: de-duplicated by OpenSSL
    (certs_dir / "notes.txt").write_text("ignored", encoding="utf-8")
    (certs_dir / "README.md").write_text("ignored", encoding="utf-8")

    assert [p.name for p in find_extra_ca_files(certs_dir)] == ["corp-root.pem", "windows-export.cer"]
    ctx = build_ssl_context(certs_dir)
    assert _ca_count(ctx) == baseline_cas + 1
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname is True  # never weakened
    assert _ca_count(build_ssl_context(certs_dir / "windows-export.cer")) == baseline_cas + 1  # single file


def test_missing_or_empty_location_means_public_cas_only(tmp_path: Path, certs_dir: Path, baseline_cas: int) -> None:
    assert find_extra_ca_files(tmp_path / "does-not-exist") == []
    assert _ca_count(build_ssl_context(tmp_path / "does-not-exist")) == baseline_cas
    assert _ca_count(build_ssl_context(certs_dir)) == baseline_cas


def test_malformed_ca_file_fails_clearly(certs_dir: Path) -> None:
    (certs_dir / "broken.pem").write_text(
        "-----BEGIN CERTIFICATE-----\nnot base64\n-----END CERTIFICATE-----\n", encoding="ascii"
    )
    with pytest.raises(TLSConfigError, match="broken.pem"):
        build_ssl_context(certs_dir)


def test_default_context_honours_extra_ca_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                              baseline_cas: int) -> None:
    custom = tmp_path / "corp-cas"
    custom.mkdir()
    (custom / "corp-root.crt").write_bytes(CA_PEM.read_bytes())
    monkeypatch.setenv("EXTRA_CA_CERTS", str(custom))
    assert _ca_count(default_ssl_context()) == baseline_cas + 1

    monkeypatch.delenv("EXTRA_CA_CERTS")  # default: ./certs relative to the CWD (tests run in tmp_path)
    assert not (tmp_path / "certs").exists()
    assert _ca_count(default_ssl_context()) == baseline_cas
    local = tmp_path / "local-run"
    (local / "certs").mkdir(parents=True)
    (local / "certs" / "corp-root.pem").write_bytes(CA_PEM.read_bytes())
    monkeypatch.chdir(local)
    assert _ca_count(default_ssl_context()) == baseline_cas + 1


def test_describe_certificate_names_the_issuer() -> None:
    info = describe_der_certificate(ssl.PEM_cert_to_DER_cert(CA_PEM.read_text(encoding="ascii")))
    assert info is not None
    assert "CN=Test Corporate Root CA" in info["issuer"] and "CN=Test Corporate Root CA" in info["subject"]


# --------------------------------------------------------------------------- error handling


def test_tls_error_detection() -> None:
    try:
        try:
            raise ssl.SSLCertVerificationError(1, "certificate verify failed")
        except ssl.SSLCertVerificationError as inner:
            raise httpx.ConnectError("handshake failed") from inner
    except httpx.ConnectError as chained:
        assert is_tls_verification_error(chained)
    assert is_tls_verification_error(httpx.ConnectError(TLS_ERROR_TEXT))
    assert not is_tls_verification_error(httpx.ConnectError("[Errno 111] Connection refused"))
    assert tls_failure_detail(httpx.ConnectError(TLS_ERROR_TEXT)) == "self-signed certificate in certificate chain"


def test_certificate_failure_is_not_retried_and_is_actionable(respx_router: respx.MockRouter) -> None:
    route = respx_router.get(TEAMS_URL).mock(side_effect=httpx.ConnectError(TLS_ERROR_TEXT))
    sleeps: list[float] = []
    client = AdoClient("contoso-test", "Payments Platform", TEST_PAT, sleep=sleeps.append)
    with client, pytest.raises(AdoTLSError) as exc:
        client.list_teams()
    assert route.call_count == 1 and sleeps == []  # no futile retries
    message = str(exc.value)
    assert "dev.azure.com" in message and "self-signed certificate in certificate chain" in message
    assert "./certs/" in message and "check-tls" in message
    assert TEST_PAT not in message


def test_transient_connect_errors_are_still_retried(respx_router: respx.MockRouter) -> None:
    route = respx_router.get(TEAMS_URL).mock(side_effect=httpx.ConnectError("[Errno 111] Connection refused"))
    sleeps: list[float] = []
    client = AdoClient("contoso-test", "Payments Platform", TEST_PAT, sleep=sleeps.append)
    with client, pytest.raises(AdoApiError) as exc:
        client.list_teams()
    assert not isinstance(exc.value, AdoTLSError)
    assert route.call_count == 3 and sleeps == [1.0, 2.0]


def test_sync_api_surfaces_tls_hint(respx_router: respx.MockRouter, app_config, secrets, db_path: Path) -> None:
    respx_router.get(TEAMS_URL).mock(side_effect=httpx.ConnectError(TLS_ERROR_TEXT))
    with pytest.raises(AdoTLSError):
        run_ado_sync(app_config, secrets, db_path)
    with db.session(db_path) as conn:
        run = db.recent_runs(conn, "ado_sync", 1)[0]
    assert run["status"] == "failed" and "AdoTLSError" in run["error"] and "./certs/" in run["error"]

    with TestClient(create_app(config=app_config, secrets=secrets, db_path=str(db_path))) as client:
        res = client.post("/api/sync/ado")
        assert res.status_code == 502 and "./certs/" in res.json()["detail"]
        assert client.get("/health").json()["tls"] == {"extra_ca_files": 0}


# --------------------------------------------------------------------------- startup & secrets


def test_app_refuses_to_start_with_unreadable_ca(monkeypatch: pytest.MonkeyPatch, certs_dir: Path, app_config,
                                                 secrets, db_path: Path) -> None:
    (certs_dir / "corp.crt").write_bytes(b"\x00\x01 definitely not a certificate")
    monkeypatch.setenv("EXTRA_CA_CERTS", str(certs_dir))
    with pytest.raises(TLSConfigError, match="corp.crt"), TestClient(
        create_app(config=app_config, secrets=secrets, db_path=str(db_path))
    ):
        pass


def test_health_counts_extra_ca_files(monkeypatch: pytest.MonkeyPatch, certs_dir: Path, app_config, secrets,
                                      db_path: Path) -> None:
    (certs_dir / "corp-root.pem").write_bytes(CA_PEM.read_bytes())
    monkeypatch.setenv("EXTRA_CA_CERTS", str(certs_dir))
    with TestClient(create_app(config=app_config, secrets=secrets, db_path=str(db_path))) as client:
        assert client.get("/health").json()["tls"] == {"extra_ca_files": 1}


def test_secrets_are_trimmed_of_windows_line_endings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ADO_PAT", "abc123\r")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://host.docker.internal:11434/\r")
    s = Secrets(_env_file=None)
    assert s.ado_pat.get_secret_value() == "abc123"
    assert s.ollama_base_url == "http://host.docker.internal:11434"
