"""Agent Card signing (A2A 1.0 section 8.4): a JWS over the JCS-canonical card.

The card is signed with an operator-provisioned Ed25519 key read from a file.
There is deliberately no JWKS endpoint and no ``jku`` header: publishing the
verification key would be new public exposure, so peers pin the public key
(``kid`` is its RFC 7638 thumbprint) that the operator hands them out of band.
Generate a key and print its public JWK with::

    python -m atlas.routes.a2a_signing generate /path/to/a2a-card-key.pem
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
from dataclasses import dataclass
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _reject_floats(value: Any) -> None:
    if isinstance(value, float):
        raise ValueError("The card contains a floating-point value")
    if isinstance(value, dict):
        for item in value.values():
            _reject_floats(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _reject_floats(item)


def canonicalize(card: dict[str, Any]) -> bytes:
    """RFC 8785 bytes of the card without ``signatures``.

    The card holds only strings, booleans, integers, arrays and objects with
    ASCII keys, for which sorted compact JSON with literal UTF-8 is the
    canonical form.
    """
    payload = {k: v for k, v in card.items() if k != "signatures"}
    _reject_floats(payload)
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def public_jwk(key: Ed25519PrivateKey) -> dict[str, str]:
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return {"kty": "OKP", "crv": "Ed25519", "x": b64url(raw)}


def thumbprint(jwk: dict[str, str]) -> str:
    """RFC 7638 thumbprint, used as the key id."""
    minimal = {"crv": jwk["crv"], "kty": jwk["kty"], "x": jwk["x"]}
    digest = hashlib.sha256(json.dumps(minimal, sort_keys=True, separators=(",", ":")).encode())
    return b64url(digest.digest())


@dataclass(frozen=True)
class Signer:
    key: Ed25519PrivateKey
    kid: str

    def sign(self, card: dict[str, Any]) -> dict[str, Any]:
        """A copy of ``card`` carrying one signature (any earlier ones are replaced)."""
        protected = b64url(json.dumps({"alg": "EdDSA", "typ": "JOSE", "kid": self.kid},
                                      sort_keys=True, separators=(",", ":")).encode())
        signing_input = f"{protected}.{b64url(canonicalize(card))}".encode("ascii")
        signed = {k: v for k, v in card.items() if k != "signatures"}
        signed["signatures"] = [{"protected": protected,
                                 "signature": b64url(self.key.sign(signing_input))}]
        return signed


_signers: dict[str, tuple[float, Signer]] = {}


def load_signer(path: str) -> Signer:
    """Read an unencrypted Ed25519 PEM key; reloaded when the file changes."""
    mtime = os.stat(path).st_mtime
    cached = _signers.get(path)
    if cached and cached[0] == mtime:
        return cached[1]
    with open(path, "rb") as handle:
        key = serialization.load_pem_private_key(handle.read(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("The card signing key must be an Ed25519 private key")
    signer = Signer(key, thumbprint(public_jwk(key)))
    _signers[path] = (mtime, signer)
    return signer


def generate_key(path: str) -> dict[str, str]:
    """Write a new Ed25519 key (mode 600, never overwriting) and return its public JWK."""
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(pem)
    jwk = public_jwk(key)
    jwk.update(kid=thumbprint(jwk), alg="EdDSA", use="sig")
    return jwk


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[0] == "generate":
        print(json.dumps({"keys": [generate_key(argv[1])]}, indent=2))
        return 0
    print("usage: python -m atlas.routes.a2a_signing generate <key-file>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
