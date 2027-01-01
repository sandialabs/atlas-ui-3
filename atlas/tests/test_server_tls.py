"""HTTPS on the ATLAS port (ATLAS_TLS_CERT_FILE / ATLAS_TLS_KEY_FILE).

The server tests use a real Uvicorn server and real handshakes.
"""

import datetime
import http.client
import logging
import socket
import ssl
import threading
import time
from pathlib import Path
from unittest.mock import Mock

import pytest
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import NameOID
from pydantic import ValidationError

from atlas.core import server_tls
from atlas.modules.config.settings import AppSettings

CERT, KEY = "ATLAS_TLS_CERT_FILE", "ATLAS_TLS_KEY_FILE"


def _write_certificate(directory: Path, name: str, key=None) -> tuple[str, str]:
    key = key or ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.timezone.utc)
    certificate = (
        x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
        .public_key(key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=1))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .sign(key, hashes.SHA256())
    )
    cert_file, key_file = directory / "tls.crt", directory / "tls.key"
    cert_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ))
    return str(cert_file), str(key_file)


def _tls12_cipher(port: int, ciphers: str) -> str | None:
    """The suite a TLS 1.2 client offering only ``ciphers`` gets, or None if refused."""
    context = ssl._create_unverified_context()
    context.maximum_version = ssl.TLSVersion.TLSv1_2
    context.set_ciphers(ciphers)
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
            with context.wrap_socket(raw) as tls:
                return tls.cipher()[0]
    except OSError:
        return None


def _served_name(port: int, server_name: str | None = "atlas") -> str:
    context = ssl._create_unverified_context()
    with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
        with context.wrap_socket(raw, server_hostname=server_name) as tls:
            certificate = x509.load_der_x509_certificate(tls.getpeercert(binary_form=True))
    return certificate.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value


async def _app(scope, receive, send):
    if scope["type"] == "lifespan":
        while True:
            message = await receive()
            await send({"type": message["type"] + ".complete"})
            if message["type"] == "lifespan.shutdown":
                return
    await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"2")]})
    await send({"type": "http.response.body", "body": b"ok"})


@pytest.fixture(autouse=True)
def _clean_marker(monkeypatch):
    # Set first, so that monkeypatch also removes what run_web_server sets.
    monkeypatch.setenv(server_tls._STARTED_WITH_TLS, "")
    monkeypatch.delenv(server_tls._STARTED_WITH_TLS)


@pytest.fixture
def running_server(tmp_path, monkeypatch):
    """A running server on a free port that looks at its files on every handshake."""
    cert_file, key_file = _write_certificate(tmp_path, "first")
    monkeypatch.setattr(server_tls, "CERTIFICATE_CHECK_SECONDS", 0.0)
    monkeypatch.setattr(server_tls, "GRACEFUL_SHUTDOWN_SECONDS", 1)
    servers = []

    class RecordedServer(uvicorn.Server):
        def __init__(self, config):
            super().__init__(config)
            servers.append(self)

    monkeypatch.setattr(uvicorn, "Server", RecordedServer)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    thread = threading.Thread(target=server_tls.run_web_server, args=(_app,), kwargs=dict(
        tls_cert_file=cert_file, tls_key_file=key_file, host="127.0.0.1", port=port, log_config=None,
    ))
    thread.start()
    deadline = time.monotonic() + 10
    while not (servers and servers[0].started) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert servers and servers[0].started

    def stop():
        servers[0].should_exit = True
        thread.join(timeout=40)
        assert not thread.is_alive()

    yield port, stop
    stop()


@pytest.fixture
def https_server(running_server):
    return running_server[0]


def test_serves_https_and_no_plain_http(https_server):
    connection = http.client.HTTPSConnection(
        "127.0.0.1", https_server, timeout=5, context=ssl._create_unverified_context()
    )
    connection.request("GET", "/")
    assert connection.getresponse().read() == b"ok"
    connection.close()
    plain = http.client.HTTPConnection("127.0.0.1", https_server, timeout=5)
    with pytest.raises((http.client.HTTPException, OSError)):
        plain.request("GET", "/")
        plain.getresponse()


@pytest.mark.parametrize("server_name", ["atlas", None])
def test_new_connections_get_a_changed_certificate(https_server, tmp_path, server_name):
    assert _served_name(https_server, server_name) == "first"
    # Another key type: loaded into the same context, OpenSSL could keep serving the old one.
    _write_certificate(tmp_path, "second", rsa.generate_private_key(public_exponent=65537, key_size=2048))
    assert _served_name(https_server, server_name) == "second"
    _write_certificate(tmp_path, "third")
    assert _served_name(https_server, server_name) == "third"


def test_tls12_ciphers_are_modern_and_unchanged_by_a_renewal(https_server, tmp_path):
    modern, outdated = "ECDHE-ECDSA-AES128-GCM-SHA256", "ECDHE-ECDSA-AES128-SHA"
    for name in ("first", "second"):
        assert _served_name(https_server) == name
        assert _tls12_cipher(https_server, modern) == modern
        assert _tls12_cipher(https_server, outdated) is None
        _write_certificate(tmp_path, "second")


def test_idle_client_does_not_hold_up_a_stop(running_server):
    port, stop = running_server
    # Never answers the server's TLS close: asyncio alone would wait 30 seconds for it.
    with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
        tls = ssl._create_unverified_context().wrap_socket(raw, server_hostname="atlas")
        tls.sendall(b"GET / HTTP/1.1\r\nHost: atlas\r\n\r\n")
        assert tls.recv(1024).startswith(b"HTTP/1.1 200")
        started = time.monotonic()
        stop()
        assert time.monotonic() - started < 10
        tls.close()


def test_open_connection_survives_a_change(https_server, tmp_path):
    connection = http.client.HTTPSConnection(
        "127.0.0.1", https_server, timeout=5, context=ssl._create_unverified_context()
    )
    connection.request("GET", "/")
    assert connection.getresponse().read() == b"ok"
    opened = connection.sock
    _write_certificate(tmp_path, "second")
    assert _served_name(https_server) == "second"
    connection.request("GET", "/")
    assert connection.getresponse().read() == b"ok"
    assert connection.sock is opened
    connection.close()


@pytest.mark.parametrize("damage", ["missing", "not PEM", "key of another certificate"])
def test_unusable_files_keep_the_previous_certificate(https_server, tmp_path, caplog, damage):
    key_file = tmp_path / "tls.key"
    if damage == "missing":
        key_file.unlink()
    elif damage == "not PEM":
        key_file.write_text("nonsense")
    else:
        other = tmp_path / "other"
        other.mkdir()
        key_file.write_bytes(Path(_write_certificate(other, "other")[1]).read_bytes())
    with caplog.at_level(logging.WARNING, logger=server_tls.logger.name):
        assert _served_name(https_server) == "first"
    assert "keeping the previous one" in caplog.text
    # And it recovers once the files are right again.
    _write_certificate(tmp_path, "second")
    assert _served_name(https_server) == "second"


def test_files_are_not_read_on_every_handshake(tmp_path):
    cert_file, key_file = _write_certificate(tmp_path, "first")
    reloader = server_tls.CertificateReloader(cert_file, key_file, check_seconds=3600)
    _write_certificate(tmp_path, "second")
    connection = Mock(context="listening")
    reloader._on_handshake(connection, None, None)
    assert connection.context == "listening"


def test_without_a_certificate_uvicorn_runs_as_before(monkeypatch):
    run = Mock()
    monkeypatch.setattr(uvicorn, "run", run)
    server_tls.run_web_server("app", tls_cert_file=None, tls_key_file=None, host="127.0.0.1", port=1)
    run.assert_called_once_with("app", host="127.0.0.1", port=1)


@pytest.mark.parametrize("options", [{"reload": True}, {"workers": 2}])
def test_several_processes_serve_https_without_renewal(monkeypatch, tmp_path, caplog, options):
    cert_file, key_file = _write_certificate(tmp_path, "first")
    run = Mock()
    monkeypatch.setattr(uvicorn, "run", run)
    with caplog.at_level(logging.WARNING, logger=server_tls.logger.name):
        server_tls.run_web_server("app", tls_cert_file=cert_file, tls_key_file=key_file, **options)
    run.assert_called_once_with(
        "app", ssl_certfile=cert_file, ssl_keyfile=key_file, ssl_ciphers=server_tls.TLS12_CIPHERS,
        timeout_graceful_shutdown=server_tls.GRACEFUL_SHUTDOWN_SECONDS, **options,
    )
    assert "needs a restart" in caplog.text


@pytest.mark.parametrize("options", [{}, {"workers": 2}])
@pytest.mark.parametrize("damage", ["missing", "directory", "not PEM", "encrypted key"])
def test_unusable_files_at_startup_name_the_settings(tmp_path, damage, options):
    cert_file, key_file = _write_certificate(tmp_path, "first")
    if damage == "missing":
        cert_file = str(tmp_path / "absent.crt")
    elif damage == "directory":
        cert_file = str(tmp_path)
    elif damage == "not PEM":
        Path(cert_file).write_text("nonsense")
    else:
        Path(key_file).write_bytes(ec.generate_private_key(ec.SECP256R1()).private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.BestAvailableEncryption(b"secret"),
        ))
    with pytest.raises(RuntimeError, match="ATLAS_TLS_CERT_FILE .* ATLAS_TLS_KEY_FILE"):
        server_tls.run_web_server("app", tls_cert_file=cert_file, tls_key_file=key_file, **options)


def test_a_renewed_certificate_keeps_the_tls_settings(monkeypatch, tmp_path):
    cert_file, key_file = _write_certificate(tmp_path, "first")
    monkeypatch.setattr(server_tls, "CERTIFICATE_CHECK_SECONDS", 0.0)
    server = Mock(return_value=Mock(started=True))
    monkeypatch.setattr(uvicorn, "Server", server)
    server_tls.run_web_server(_app, tls_cert_file=cert_file, tls_key_file=key_file, log_config=None)
    listening = server.call_args.args[0].ssl
    _write_certificate(tmp_path, "second")
    connection = Mock(context=listening)
    listening.sni_callback(connection, None, listening)
    renewed = connection.context
    assert renewed is not listening
    for setting in ("minimum_version", "maximum_version", "options", "verify_mode", "verify_flags"):
        assert getattr(renewed, setting) == getattr(listening, setting), setting
    assert renewed.get_ciphers() == listening.get_ciphers()


@pytest.mark.parametrize("workers, by_name", [("1", False), ("2", True)])
def test_atlas_server_gives_uvicorn_an_import_string_for_workers(monkeypatch, workers, by_name):
    from atlas import server_cli
    from atlas.main import app

    monkeypatch.setenv("ATLAS_HOST", "127.0.0.1")
    monkeypatch.setattr("atlas.core.security_config.validate_debug_configuration", Mock())
    run = Mock()
    monkeypatch.setattr(server_tls, "run_web_server", run)
    server_cli.run_server(server_cli.build_parser().parse_args(["--workers", workers]))
    assert run.call_args.args == ("atlas.main:app" if by_name else app,)


def test_refuses_plain_http_when_a_certificate_is_configured(monkeypatch, tmp_path):
    server_tls.require_https_server(None)
    with pytest.raises(RuntimeError, match="would serve plain HTTP"):
        server_tls.require_https_server("/etc/atlas/tls/tls.crt")
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: server_tls.require_https_server("c"))
    cert_file, key_file = _write_certificate(tmp_path, "first")
    server_tls.run_web_server("app", tls_cert_file=cert_file, tls_key_file=key_file, workers=2)


def test_settings_need_both_files_or_neither(monkeypatch):
    monkeypatch.delenv(CERT, raising=False)
    monkeypatch.delenv(KEY, raising=False)
    settings = AppSettings(_env_file=None)
    assert settings.atlas_tls_cert_file is None and settings.atlas_tls_key_file is None
    for name in (CERT, KEY):
        monkeypatch.setenv(name, "/etc/atlas/tls/file")
        with pytest.raises(ValidationError, match="Set both ATLAS_TLS_CERT_FILE and ATLAS_TLS_KEY_FILE"):
            AppSettings(_env_file=None)
        monkeypatch.delenv(name)
    monkeypatch.setenv(CERT, "c")
    monkeypatch.setenv(KEY, "k")
    settings = AppSettings(_env_file=None)
    assert (settings.atlas_tls_cert_file, settings.atlas_tls_key_file) == ("c", "k")
