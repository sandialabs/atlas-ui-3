# ruff: noqa: F811  (fixtures are imported from test_a2a_routes)
"""Agent Card: legacy auth marker for older clients, and the optional signature."""
import base64
import json
import os
import stat

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from atlas.routes import a2a_signing
from atlas.tests.test_a2a_routes import client_for, runs  # noqa: F401


def unb64(data):
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def verify(card, jwk):
    """Independent verifier: JWS over protected + '.' + b64url(JCS(card without signatures))."""
    entry = card["signatures"][0]
    header = json.loads(unb64(entry["protected"]))
    payload = {k: v for k, v in card.items() if k != "signatures"}
    canon = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    signing_input = (entry["protected"] + "."
                     + a2a_signing.b64url(canon.encode())).encode("ascii")
    key = Ed25519PublicKey.from_public_bytes(unb64(jwk["x"]))
    key.verify(unb64(entry["signature"]), signing_input)
    return header


@pytest.fixture
def key_file(tmp_path):
    path = tmp_path / "card-key.pem"
    jwk = a2a_signing.generate_key(str(path))
    return str(path), jwk


# --- legacy auth marker (Hermes a2a_discover reads card["security"]) ------------


async def test_card_marks_auth_required_for_legacy_readers(client_for):
    async with client_for() as client:
        card = (await client.get("/.well-known/agent-card.json")).json()
    assert card["security"] == [{"peerBearer": []}]
    assert card["securityRequirements"] == [{"schemes": {"peerBearer": {"list": []}}}]
    assert "peerBearer" in card["securitySchemes"]


# --- signing ----------------------------------------------------------------------


async def test_card_is_unsigned_without_a_key(client_for):
    async with client_for() as client:
        card = (await client.get("/.well-known/agent-card.json")).json()
    assert "signatures" not in card


async def test_signed_card_verifies_and_detects_tampering(client_for, key_file):
    path, jwk = key_file
    async with client_for(a2a_card_signing_key_file=path) as client:
        card = (await client.get("/.well-known/agent-card.json")).json()
        again = (await client.get("/.well-known/agent-card.json")).json()
    header = verify(card, jwk)
    assert header == {"alg": "EdDSA", "typ": "JOSE", "kid": jwk["kid"]}
    assert card == again  # Ed25519 is deterministic
    forged = json.loads(json.dumps(card))
    forged["supportedInterfaces"][0]["url"] = "https://evil.example/a2a"
    with pytest.raises(InvalidSignature):
        verify(forged, jwk)


async def test_signature_does_not_publish_the_key(client_for, key_file):
    path, jwk = key_file
    async with client_for(a2a_card_signing_key_file=path) as client:
        card = (await client.get("/.well-known/agent-card.json")).json()
        jwks = await client.get("/.well-known/jwks.json")
    header = json.loads(unb64(card["signatures"][0]["protected"]))
    assert set(header) == {"alg", "typ", "kid"}  # no jku, no embedded jwk
    assert jwk["x"] not in json.dumps(card)
    assert jwks.status_code == 404


async def test_unusable_signing_key_fails_closed(client_for, tmp_path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    rsa_key = tmp_path / "rsa.pem"
    rsa_key.write_bytes(rsa.generate_private_key(65537, 2048).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()))
    garbage = tmp_path / "bad.pem"
    garbage.write_text("not a key")
    for path in (str(tmp_path / "missing.pem"), str(rsa_key), str(garbage)):
        async with client_for(a2a_card_signing_key_file=path) as client:
            response = await client.get("/.well-known/agent-card.json")
        assert response.status_code == 503


def test_generate_key_is_private_and_never_overwrites(tmp_path, capsys):
    path = str(tmp_path / "k.pem")
    assert a2a_signing.main(["generate", path]) == 0
    printed = json.loads(capsys.readouterr().out)["keys"][0]
    assert printed["kty"] == "OKP" and printed["crv"] == "Ed25519" and printed["kid"]
    assert "d" not in printed  # public half only
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    with pytest.raises(FileExistsError):
        a2a_signing.generate_key(path)
    assert a2a_signing.main([]) == 2


def test_canonicalization_rules():
    assert a2a_signing.canonicalize({"b": 1, "a": "é", "signatures": [1]}) == (
        '{"a":"é","b":1}'.encode())
    with pytest.raises(ValueError):
        a2a_signing.canonicalize({"x": 1.5})
