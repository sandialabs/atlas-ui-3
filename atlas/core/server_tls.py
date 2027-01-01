"""Run the web server, over HTTPS when a certificate is configured.

``ATLAS_TLS_CERT_FILE`` and ``ATLAS_TLS_KEY_FILE`` make Uvicorn serve HTTPS (and
WSS) on the ATLAS port, for deployments that encrypt the hop between the
proxy or load balancer and ATLAS.

Such certificates are short-lived and are replaced on disk while the server
runs (cert-manager, a mounted Kubernetes Secret). Uvicorn reads them only at
startup, and restarting ATLAS drops every open chat, so new
connections pick up a changed certificate here. Open connections keep theirs.
"""

import logging
import os
import ssl
import sys
import time
from pathlib import Path
from typing import Any, Optional, Tuple

logger = logging.getLogger(__name__)

# Seconds between looks at the files, at most: they are read while a client
# connects, so an idle server does nothing.
CERTIFICATE_CHECK_SECONDS = 10.0

# For TLS 1.2; TLS 1.3 has its own. Set explicitly because Uvicorn's default
# ("TLSv1") leaves only CBC-SHA1 suites under current OpenSSL security levels, which
# modern proxies do not offer, and so that a renewal does not change what is accepted.
TLS12_CIPHERS = "ECDHE+AESGCM:ECDHE+CHACHA20"

# A client that never answers the TLS close would otherwise hold up a stop for
# 30 seconds, by which time Kubernetes kills the process mid-shutdown.
GRACEFUL_SHUTDOWN_SECONDS = 10

# Set for this process and the ones Uvicorn starts from it, see require_https_server.
_STARTED_WITH_TLS = "_ATLAS_SERVER_STARTED_WITH_TLS"


def _load_certificate(cert_file: str, key_file: str) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.set_ciphers(TLS12_CIPHERS)
    # The empty password keeps an encrypted key from prompting on a terminal.
    context.load_cert_chain(cert_file, key_file, password="")
    return context


class CertificateReloader:
    """Serves the certificate currently in the files to each new connection.

    Installed as the listening context's ``sni_callback``, which OpenSSL calls
    for every handshake, also when the client names no server. Files that
    cannot be loaded are logged, and the last good certificate stays in use.

    A changed certificate gets a context of its own. Loading it into the
    listening context would add it next to the old one when the key type
    differs, and OpenSSL could go on serving the old one.
    """

    def __init__(self, cert_file: str, key_file: str, check_seconds: float) -> None:
        self._cert_file = cert_file
        self._key_file = key_file
        self._check_seconds = check_seconds
        self._seen = self._read()
        self._checked_at = time.monotonic()
        self._renewed: Optional[ssl.SSLContext] = None

    def install(self, listening: ssl.SSLContext) -> None:
        listening.sni_callback = self._on_handshake

    def _read(self) -> Tuple[bytes, bytes]:
        return Path(self._cert_file).read_bytes(), Path(self._key_file).read_bytes()

    def _on_handshake(self, connection: Any, _server_name: Optional[str], _listening: ssl.SSLContext) -> None:
        now = time.monotonic()
        if now - self._checked_at >= self._check_seconds:
            self._checked_at = now
            self._reload_if_changed()
        if self._renewed is not None:
            connection.context = self._renewed

    def _reload_if_changed(self) -> None:
        # An exception here would fail the client's handshake.
        try:
            content = self._read()
            if content == self._seen:
                return
            context = _load_certificate(self._cert_file, self._key_file)
        except (OSError, ValueError) as exc:  # ssl.SSLError is an OSError
            logger.warning(
                "Cannot load the changed TLS certificate, keeping the previous one: %s", type(exc).__name__
            )
            return
        self._renewed, self._seen = context, content
        logger.info("Loaded the changed TLS certificate for new connections")


def require_https_server(tls_cert_file: Optional[str]) -> None:
    """Refuse to start when a certificate is configured but not used.

    ``uvicorn main:app`` does not go through ``run_web_server`` and would serve plain
    HTTP on a port the operator believes is encrypted.
    """
    if tls_cert_file and not os.environ.get(_STARTED_WITH_TLS):
        raise RuntimeError(
            "ATLAS_TLS_CERT_FILE is set, but this server was not started with it and would serve plain "
            "HTTP. Start ATLAS with `python main.py` or `atlas-server`, or unset ATLAS_TLS_CERT_FILE and "
            "ATLAS_TLS_KEY_FILE."
        )


def run_web_server(app: Any, *, tls_cert_file: Optional[str], tls_key_file: Optional[str], **options: Any) -> None:
    """``uvicorn.run``, over HTTPS when both files are given.

    With several workers or auto-reload, Uvicorn starts the server in other
    processes, which read the certificate only when they start.
    """
    import uvicorn

    if not (tls_cert_file and tls_key_file):
        uvicorn.run(app, **options)
        return

    try:
        _load_certificate(tls_cert_file, tls_key_file)
    except (OSError, ValueError) as exc:  # ssl.SSLError is an OSError
        raise RuntimeError(
            f"Cannot load the certificate in ATLAS_TLS_CERT_FILE ({tls_cert_file}) with the key in "
            f"ATLAS_TLS_KEY_FILE ({tls_key_file}): {exc}"
        ) from exc

    os.environ[_STARTED_WITH_TLS] = "1"
    options.update(
        ssl_certfile=tls_cert_file, ssl_keyfile=tls_key_file, ssl_ciphers=TLS12_CIPHERS,
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS,
    )
    if options.get("reload") or (options.get("workers") or 1) > 1:
        logger.warning("A renewed TLS certificate needs a restart with --reload or --workers")
        uvicorn.run(app, **options)
        return

    # Read before Uvicorn loads them: a change in between is then noticed.
    reloader = CertificateReloader(tls_cert_file, tls_key_file, CERTIFICATE_CHECK_SECONDS)
    config = uvicorn.Config(app, **options)
    config.load()
    reloader.install(config.ssl)
    server = uvicorn.Server(config)
    try:
        server.run()
    except KeyboardInterrupt:  # as uvicorn.run
        pass
    if not server.started:
        sys.exit(3)
