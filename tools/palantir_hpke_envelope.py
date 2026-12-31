"""HPKE-style sealed response envelope for the Palantir diagnostic channel.

Confidentiality: ephemeral X25519 ECDH to the recipient's static X25519 key,
HKDF-SHA256 key schedule, AES-256-GCM. Authenticity: the existing Ed25519
responder key signs the canonical envelope with the ciphertext inside, so the
signature covers both the header and the encrypted body. Binding: the signed
header carries the request_id and the sha256 digest of the exact signed
request wire, so a sealed reply proves which signed request it answers.

No plaintext fallback: any structural, signature, binding or decryption
failure raises ValueError. The sealed wire is canonical JSON no larger than
protocol.MAX_WIRE, so it fits the existing durable journal response slot
unchanged (hex storage bound of tools.github_diagnostic_journal). Historical
verification mirrors the journal semantics via verify_historical_envelope.

This module is offline: no network, service, runtime wiring, key loading or
plaintext transport option. Snapshot safety validation is reused from the
existing signed diagnostic protocol.
"""
from __future__ import annotations

import hashlib
import json
import os
import re

from Crypto.Cipher import AES
from Crypto.Hash import SHA256
from Crypto.Protocol.DH import key_agreement
from Crypto.Protocol.KDF import HKDF
from Crypto.PublicKey import ECC
from Crypto.PublicKey.ECC import EccKey, EccXPoint
from Crypto.Signature import eddsa

from tools import github_diagnostic_protocol as protocol

SUITE = "X25519-HKDF-SHA256-AES-256-GCM"
ENVELOPE_VERSION = 1
# Reserve wire room for the signed header, GCM tag and hex overhead.
MAX_PLAINTEXT = 1408

_ENVELOPE_FIELDS = {"version", "operation", "audience", "request_id",
                    "request_digest", "observed_at", "ephemeral", "nonce",
                    "ciphertext", "tag", "signature"}
_HEX32 = re.compile(r"[0-9a-f]{32}\Z")
_HEX24 = re.compile(r"[0-9a-f]{24}\Z")
_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
_HEX128 = re.compile(r"[0-9a-f]{128}\Z")


def _x25519(key: EccKey, private: bool) -> None:
    if (not isinstance(key, EccKey) or key.curve != "Curve25519"
            or key.has_private() != private):
        raise ValueError("invalid recipient key")


def _derive(shared: bytes, audience: str, request_id: str) -> bytes:
    info = protocol._canonical({"suite": SUITE, "audience": audience,
                                "request_id": request_id})
    return HKDF(master=shared, key_len=32,
                salt=SHA256.new(b"BybitScanner-Palantir-HPKE-v1/key").digest(),
                context=info, hashmod=SHA256)


def _signed(kind: str, envelope: dict, key: EccKey) -> str:
    protocol._key(key, True)
    message = b"BybitScanner-Palantir-HPKE-v1/" + kind.encode("ascii")
    message += b"\x00" + protocol._canonical(envelope)
    return eddsa.new(key, "rfc8032").sign(message).hex()


def _authenticate(envelope: dict, signature: str, responder_public: EccKey) -> None:
    protocol._key(responder_public, False)
    if not _HEX128.fullmatch(signature):
        raise ValueError("invalid envelope signature")
    message = (b"BybitScanner-Palantir-HPKE-v1/response\x00"
               + protocol._canonical(envelope))
    try:
        eddsa.new(responder_public, "rfc8032").verify(message, bytes.fromhex(signature))
    except ValueError:
        raise ValueError("envelope authentication failed") from None


def _parse(wire: bytes) -> dict:
    if type(wire) is not bytes or not 0 < len(wire) <= protocol.MAX_WIRE:
        raise ValueError("invalid envelope size")
    try:
        envelope = json.loads(wire.decode("ascii"),
                              object_pairs_hook=protocol._unique_pairs)
        if (type(envelope) is not dict or set(envelope) != _ENVELOPE_FIELDS
                or wire != protocol._canonical(envelope)
                or envelope["version"] != ENVELOPE_VERSION
                or not _HEX32.fullmatch(envelope["audience"])
                or not _HEX32.fullmatch(envelope["request_id"])
                or not _HEX64.fullmatch(envelope["request_digest"])
                or not _HEX64.fullmatch(envelope["ephemeral"])
                or not _HEX24.fullmatch(envelope["nonce"])
                or not _HEX32.fullmatch(envelope["tag"])
                or type(envelope["observed_at"]) is not int
                or not envelope["ciphertext"].isascii()
                or len(envelope["ciphertext"]) % 2
                or not 0 < len(envelope["ciphertext"]) <= 2 * (MAX_PLAINTEXT + 16)
                or any(c not in "0123456789abcdef" for c in envelope["ciphertext"])):
            raise ValueError("invalid envelope")
        return envelope
    except (ValueError, TypeError, RecursionError, UnicodeError):
        raise ValueError("invalid envelope") from None


def seal_response(*, snapshot, request, request_wire, responder_key,
                  recipient_public, audience, observed_at) -> bytes:
    """Seal a validated snapshot for one verified signed request.

    request must be the payload already authenticated by protocol.process_request
    and request_wire the exact verified request bytes; both come from the same
    verified exchange, never from the public channel directly.
    """
    protocol._key(responder_key, True)
    _x25519(recipient_public, False)
    if type(request_wire) is not bytes or not 0 < len(request_wire) <= protocol.MAX_WIRE:
        raise ValueError("invalid request wire")
    protocol._request(request, audience, observed_at)
    snapshot = protocol._safe_reply(snapshot, request, observed_at)
    plaintext = protocol._canonical({"authority": "OBSERVATION_ONLY",
                                     "snapshot": snapshot})
    if len(plaintext) > MAX_PLAINTEXT:
        raise ValueError("plaintext exceeds envelope bound")
    ephemeral = ECC.generate(curve="Curve25519")
    shared = key_agreement(static_priv=ephemeral, static_pub=recipient_public,
                           kdf=lambda value: value)
    key = _derive(shared, audience, request["request_id"])
    nonce = os.urandom(12)
    aad = protocol._canonical({
        "version": ENVELOPE_VERSION, "operation": request["operation"],
        "audience": audience, "request_id": request["request_id"],
        "request_digest": hashlib.sha256(request_wire).hexdigest(),
        "observed_at": observed_at,
        "ephemeral": ephemeral.public_key().export_key(format="raw").hex(),
        "nonce": nonce.hex()})
    cipher = AES.new(key, AES.MODE_GCM, nonce=nonce)
    cipher.update(aad)
    ciphertext, tag = cipher.encrypt_and_digest(plaintext)
    envelope = {"version": ENVELOPE_VERSION, "operation": request["operation"],
                "audience": audience, "request_id": request["request_id"],
                "request_digest": hashlib.sha256(request_wire).hexdigest(),
                "observed_at": observed_at,
                "ephemeral": ephemeral.public_key().export_key(format="raw").hex(),
                "nonce": nonce.hex(), "ciphertext": ciphertext.hex(), "tag": tag.hex()}
    wire = protocol._canonical({**envelope,
                                "signature": _signed("response", envelope, responder_key)})
    if len(wire) > protocol.MAX_WIRE:
        raise ValueError("envelope exceeds wire bound")
    return wire


def open_response(wire, *, issuer_public, responder_public, recipient_key,
                  audience, expected_request_wire, now):
    """Authenticate, bind and decrypt one sealed reply. Fail-closed throughout."""
    protocol._key(issuer_public, False)
    protocol._key(responder_public, False)
    _x25519(recipient_key, True)
    if type(expected_request_wire) is not bytes:
        raise ValueError("invalid request wire")
    envelope = _parse(wire)
    _authenticate({k: v for k, v in envelope.items() if k != "signature"},
                  envelope["signature"], responder_public)
    request = protocol._verify("request", expected_request_wire, issuer_public)
    protocol._request(request, audience, now)
    if (envelope["operation"] != request["operation"]
            or envelope["audience"] != audience
            or envelope["request_id"] != request["request_id"]
            or envelope["request_digest"] != hashlib.sha256(expected_request_wire).hexdigest()
            or not request["issued_at"] <= envelope["observed_at"] <= now):
        raise ValueError("envelope correlation unproven")
    ephemeral = EccKey(curve="Curve25519",
                       point=EccXPoint(int.from_bytes(bytes.fromhex(envelope["ephemeral"]),
                                                    "little"), "Curve25519"))
    shared = key_agreement(static_priv=recipient_key, static_pub=ephemeral,
                           kdf=lambda value: value)
    key = _derive(shared, audience, request["request_id"])
    aad = protocol._canonical({k: envelope[k] for k in _ENVELOPE_FIELDS
                               if k not in ("ciphertext", "tag", "signature")})
    try:
        cipher = AES.new(key, AES.MODE_GCM, nonce=bytes.fromhex(envelope["nonce"]))
        cipher.update(aad)
        plaintext = cipher.decrypt_and_verify(bytes.fromhex(envelope["ciphertext"]),
                                              bytes.fromhex(envelope["tag"]))
        body = json.loads(plaintext.decode("ascii"),
                          object_pairs_hook=protocol._unique_pairs)
        if (type(body) is not dict
                or set(body) != {"authority", "snapshot"}
                or body["authority"] != "OBSERVATION_ONLY"
                or plaintext != protocol._canonical(body)):
            raise ValueError("invalid sealed body")
    except (ValueError, TypeError, RecursionError, UnicodeError):
        raise ValueError("envelope decryption failed") from None
    return {"observed_at": envelope["observed_at"],
            "snapshot": protocol._safe_reply(body["snapshot"], request,
                                             envelope["observed_at"])}


def verify_historical_envelope(wire, *, issuer_public, responder_public,
                               recipient_key, audience, expected_request_wire, now):
    """Prove original validity; never present a delayed receipt as current."""
    envelope = _parse(wire)
    _authenticate({k: v for k, v in envelope.items() if k != "signature"},
                  envelope["signature"], responder_public)
    observed = envelope["observed_at"]
    if type(now) is not int or not 0 <= observed <= now:
        raise ValueError("unproven historical observation time")
    result = open_response(wire, issuer_public=issuer_public,
                           responder_public=responder_public,
                           recipient_key=recipient_key, audience=audience,
                           expected_request_wire=expected_request_wire, now=observed)
    return {"observed_at": observed, "fresh": False, "snapshot": result["snapshot"]}
