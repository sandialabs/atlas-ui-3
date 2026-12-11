"""Protecting OIDC login sessions kept in shared storage (issue #1292).

A session holds the user's access and refresh tokens. In a horizontally
scaled deployment it lives in Redis, which is shared coordination state, not
a credential vault: anyone with read access to Redis (an operator, a backup, a
memory dump) must not be able to lift a refresh token out of it.

So every stored session is encrypted with Fernet (AES-128-CBC with an
HMAC-SHA256 tag), and every key that names a session or a user is an
HMAC-SHA256 of the session id or user id rather than the value itself: the
cookie's session id never appears in Redis, and neither does a user's email.

Key material, in order of preference:

1. ``OIDC_SESSION_ENCRYPTION_KEY`` -- one or more comma-separated keys. Each
   is either a Fernet key (url-safe base64 of 32 bytes) or a high-entropy
   random string run through HKDF-SHA256 (not a password KDF: a short,
   guessable passphrase is brute-forceable by anyone who can read Redis). The first key encrypts; every listed key
   decrypts, so a key is rotated by putting the new one first and dropping
   the old one once sessions written with it have expired.
2. Otherwise a key derived from ``OIDC_SESSION_SECRET`` with HKDF-SHA256 and a
   label of its own, so the cookie-signing key and the storage key are never
   the same bytes. Every replica must already share that secret for the
   signed cookie to verify, so this needs no extra configuration.

All primitives (AES, HMAC-SHA256, HKDF-SHA256) are FIPS-approved.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
from typing import Any, Dict, List, Optional

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

# HKDF "info" labels: one per purpose, so no two uses share key bytes.
_ENCRYPTION_LABEL = b"atlas-oidc-session-store-encryption-v1"
_KEY_HASH_LABEL = b"atlas-oidc-session-store-key-hash-v1"


class OIDCSessionCipherError(Exception):
    """A stored session could not be decrypted or decoded.

    Raised, never swallowed into "no session": a replica whose key differs
    from the one that wrote the session must fail closed with a clear error,
    not log every user out into a login loop.
    """


def _hkdf(secret: bytes, label: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=label).derive(secret)


def _fernet_for(key_text: str) -> Fernet:
    """A Fernet instance for one configured key or passphrase."""
    raw = key_text.strip().encode()
    # Only the exact form Fernet.generate_key() produces counts as a key:
    # 44 characters of url-safe base64, padded, decoding to 32 bytes. Anything
    # else (a 43-character token_urlsafe(32), say) is material to derive from,
    # so the scheme never depends on how leniently a string happens to decode.
    is_fernet_key = False
    if len(raw) == 44 and raw.endswith(b"="):
        try:
            decoded = base64.b64decode(raw, altchars=b"-_", validate=True)
            is_fernet_key = len(decoded) == 32
        except (binascii.Error, ValueError):
            is_fernet_key = False  # not base64: material to derive from
    if is_fernet_key:
        return Fernet(raw)
    return Fernet(base64.urlsafe_b64encode(_hkdf(raw, _ENCRYPTION_LABEL)))


class OIDCSessionCipher:
    """Encrypts session payloads and names storage keys for one deployment."""

    def __init__(self, session_secret: str, encryption_keys: Optional[str] = None):
        if not session_secret and not (encryption_keys or "").strip():
            raise ValueError(
                "The shared OIDC session store needs OIDC_SESSION_SECRET "
                "(or OIDC_SESSION_ENCRYPTION_KEY) to protect stored sessions"
            )
        keys: List[str] = [k for k in (encryption_keys or "").split(",") if k.strip()]
        if keys:
            fernets = [_fernet_for(k) for k in keys]
        else:
            derived = _hkdf(session_secret.encode(), _ENCRYPTION_LABEL)
            fernets = [Fernet(base64.urlsafe_b64encode(derived))]
        self._fernet = MultiFernet(fernets)
        # Key names depend on OIDC_SESSION_SECRET (always set when OIDC login
        # is enabled), never on the encryption key, so rotating the
        # encryption key does not orphan every stored session.
        hash_source = session_secret or keys[0]
        self._hash_key = _hkdf(hash_source.encode(), _KEY_HASH_LABEL)

    def key_id(self, value: str) -> str:
        """The storage name for a session id or a normalized user id."""
        return hmac.new(self._hash_key, value.encode(), hashlib.sha256).hexdigest()

    def encrypt(self, payload: Dict[str, Any]) -> bytes:
        return self._fernet.encrypt(json.dumps(payload, separators=(",", ":")).encode())

    def decrypt(self, blob: bytes) -> Dict[str, Any]:
        try:
            data = json.loads(self._fernet.decrypt(blob))
        except InvalidToken as exc:
            raise OIDCSessionCipherError(
                "a stored OIDC session could not be decrypted; every replica must"
                " share OIDC_SESSION_SECRET and OIDC_SESSION_ENCRYPTION_KEY"
            ) from exc
        except (ValueError, TypeError) as exc:
            raise OIDCSessionCipherError("a stored OIDC session is malformed") from exc
        if not isinstance(data, dict):
            raise OIDCSessionCipherError("a stored OIDC session is malformed")
        return data


def build_cipher_from_settings(app_settings: Any) -> OIDCSessionCipher:
    return OIDCSessionCipher(
        app_settings.oidc_session_secret or "",
        getattr(app_settings, "oidc_session_encryption_key", None),
    )
