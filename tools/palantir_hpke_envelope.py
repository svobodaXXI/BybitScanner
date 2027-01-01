"""HPKE-sealed response envelope (RFC 9180) for the Palantir diagnostic channel.

Confidentiality: Crypto.Protocol.HPKE in base mode — DHKEM(X25519, HKDF-SHA256),
HKDF-SHA256 key schedule, AES-256-GCM — with info binding the sealed reply to
the audience, the request_id and the recipient key. Authenticity: the existing
Ed25519 responder key signs the canonical envelope with the ciphertext inside,
so the signature covers both the header and the encrypted body. Binding: the
signed header carries the request_id, the sha256 digest of the exact signed
request wire and the recipient X25519 public key, so a sealed reply proves
which signed request it answers and which key may open it.

No plaintext fallback: any structural, signature, binding or decryption
failure raises ValueError. verify_envelope authenticates and correlates the
signed envelope without the recipient private key, which is what the durable
journal needs to check a stored receipt; open_response additionally requires
the recipient private key and is the only path to the plaintext. The wire is
canonical JSON no larger than protocol.MAX_WIRE, so it fits the existing
durable journal response slot unchanged.

This module is offline: no network, service, runtime wiring or key loading.
Snapshot safety validation is reused from the existing signed diagnostic
protocol.
"""
from __future__ import annotations

import hashlib
import json
import re

from Crypto.Protocol import HPKE
from Crypto.PublicKey.ECC import EccKey, EccXPoint
from Crypto.Signature import eddsa

from tools import github_diagnostic_protocol as protocol

# RFC 9180: base mode, DHKEM(X25519, HKDF-SHA256), HKDF-SHA256, AES-256-GCM.
SUITE = "HPKE-RFC9180-DHKEM-X25519-HKDF-SHA256-AES-256-GCM"
ENVELOPE_VERSION = 1
# Reserve wire room for the signed header and hex overhead: plaintext 1728
# seals to a canonical wire well within protocol.MAX_WIRE (4096).
MAX_PLAINTEXT = 1728

_ENVELOPE_FIELDS = {"version", "operation", "audience", "request_id",
                    "request_digest", "observed_at", "recipient", "enc",
                    "ciphertext", "signature"}
# AAD-protected header; "enc" is HPKE-internal and bound by the key schedule.
_HEADER_FIELDS = {"version", "operation", "audience", "request_id",
                  "request_digest", "observed_at", "recipient"}
_HEX32 = re.compile(r"[0-9a-f]{32}\Z")
_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
_HEX128 = re.compile(r"[0-9a-f]{128}\Z")


def _x25519(key: EccKey, private: bool) -> None:
    if (not isinstance(key, EccKey) or key.curve != "Curve25519"
            or key.has_private() != private):
        raise ValueError("invalid recipient key")


def import_recipient(value: str) -> EccKey:
    """Rebuild the bound X25519 public key from its raw wire form."""
    if type(value) is not str or not _HEX64.fullmatch(value):
        raise ValueError("invalid recipient key")
    point = EccXPoint(int.from_bytes(bytes.fromhex(value), "little"), "Curve25519")
    return EccKey(curve="Curve25519", point=point)


def recipient_key_from_seed(seed: str) -> EccKey:
    """Local owner-side key from a protected seed; never published."""
    if type(seed) is not str or not _HEX64.fullmatch(seed):
        raise ValueError("invalid recipient seed")
    return EccKey(curve="Curve25519", seed=bytes.fromhex(seed))


def is_envelope(wire) -> bool:
    """Structural sealed-envelope check for transport/journal guards."""
    try:
        _parse(wire)
        return True
    except ValueError:
        return False


def _info(audience: str, request_id: str, recipient: str) -> bytes:
    # Key commitment: unseal succeeds only for this audience, request and key.
    return protocol._canonical({"suite": SUITE, "audience": audience,
                                "request_id": request_id, "recipient": recipient})


def _header(envelope: dict) -> dict:
    return {k: envelope[k] for k in _HEADER_FIELDS}


def _authenticate(envelope: dict, responder_public: EccKey) -> None:
    protocol._key(responder_public, False)
    signed = {k: v for k, v in envelope.items() if k != "signature"}
    message = (b"BybitScanner-Palantir-HPKE-v1/response\x00"
               + protocol._canonical(signed))
    try:
        eddsa.new(responder_public, "rfc8032").verify(
            message, bytes.fromhex(envelope["signature"]))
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
                or not _HEX64.fullmatch(envelope["recipient"])
                or not _HEX64.fullmatch(envelope["enc"])
                or not _HEX128.fullmatch(envelope["signature"])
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
    recipient = recipient_public.public_key().export_key(format="raw").hex()
    # The authenticated request must name this exact recipient key; a sealed
    # reply is never produced for a key the issuer did not bind.
    if request.get(protocol.RECIPIENT_FIELD) != recipient:
        raise ValueError("recipient does not match authenticated request")
    snapshot = protocol._safe_reply(snapshot, request, observed_at)
    plaintext = protocol._canonical({"authority": protocol._receipt_authority(request),
                                     "snapshot": snapshot})
    if len(plaintext) > MAX_PLAINTEXT:
        raise ValueError("plaintext exceeds envelope bound")
    header = {"version": ENVELOPE_VERSION, "operation": request["operation"],
              "audience": audience, "request_id": request["request_id"],
              "request_digest": hashlib.sha256(request_wire).hexdigest(),
              "observed_at": observed_at, "recipient": recipient}
    cipher = HPKE.new(receiver_key=recipient_public,
                      aead_id=HPKE.AEAD.AES256_GCM,
                      info=_info(audience, request["request_id"], recipient))
    ciphertext = cipher.seal(plaintext, protocol._canonical(header))
    envelope = dict(header, enc=cipher.enc.hex(), ciphertext=ciphertext.hex())
    signature = eddsa.new(responder_key, "rfc8032").sign(
        b"BybitScanner-Palantir-HPKE-v1/response\x00"
        + protocol._canonical(envelope)).hex()
    wire = protocol._canonical(dict(envelope, signature=signature))
    if len(wire) > protocol.MAX_WIRE:
        raise ValueError("envelope exceeds wire bound")
    return wire


def verify_envelope(wire, *, issuer_public, responder_public, audience,
                    expected_request_wire, now):
    """Authenticate and correlate the signed envelope without the recipient key.

    This is the durable journal check: signature over header and ciphertext,
    plus proof that the envelope answers one exact, still-valid signed request
    and names the intended recipient key. It never exposes plaintext.
    """
    protocol._key(issuer_public, False)
    protocol._key(responder_public, False)
    if type(expected_request_wire) is not bytes:
        raise ValueError("invalid request wire")
    envelope = _parse(wire)
    _authenticate(envelope, responder_public)
    request = protocol._verify("request", expected_request_wire, issuer_public)
    protocol._request(request, audience, now)
    # A sealed envelope answers only a request that binds its recipient key;
    # legacy V1 requests without the binding never carry an envelope.
    if protocol.RECIPIENT_FIELD not in request:
        raise ValueError("envelope requires recipient binding in request")
    if (envelope["operation"] != request["operation"]
            or envelope["audience"] != audience
            or envelope["request_id"] != request["request_id"]
            or envelope["request_digest"] != hashlib.sha256(expected_request_wire).hexdigest()
            or not request["issued_at"] <= envelope["observed_at"] <= now
            or envelope["recipient"] != request[protocol.RECIPIENT_FIELD]):
        raise ValueError("envelope correlation unproven")
    return {"operation": envelope["operation"],
            "observed_at": envelope["observed_at"],
            "recipient": envelope["recipient"]}


def open_response(wire, *, issuer_public, responder_public, recipient_key,
                  audience, expected_request_wire, now):
    """Verify, bind and unseal one reply. Fail-closed throughout."""
    _x25519(recipient_key, True)
    envelope = _parse(wire)
    verify_envelope(wire, issuer_public=issuer_public,
                    responder_public=responder_public, audience=audience,
                    expected_request_wire=expected_request_wire, now=now)
    request = protocol._verify("request", expected_request_wire, issuer_public)
    recipient = recipient_key.public_key().export_key(format="raw").hex()
    if envelope["recipient"] != recipient:
        raise ValueError("envelope recipient mismatch")
    try:
        cipher = HPKE.new(receiver_key=recipient_key,
                          aead_id=HPKE.AEAD.AES256_GCM,
                          info=_info(audience, envelope["request_id"], recipient),
                          enc=bytes.fromhex(envelope["enc"]))
        plaintext = cipher.unseal(bytes.fromhex(envelope["ciphertext"]),
                                  protocol._canonical(_header(envelope)))
        body = json.loads(plaintext.decode("ascii"),
                          object_pairs_hook=protocol._unique_pairs)
        if (type(body) is not dict
                or set(body) != {"authority", "snapshot"}
                or body["authority"] != protocol._receipt_authority(request)
                or plaintext != protocol._canonical(body)):
            raise ValueError("invalid sealed body")
    except (ValueError, TypeError, RecursionError, UnicodeError):
        raise ValueError("envelope unseal failed") from None
    return {"observed_at": envelope["observed_at"],
            "snapshot": protocol._safe_reply(body["snapshot"], request,
                                             envelope["observed_at"])}


def verify_historical_envelope(wire, *, issuer_public, responder_public,
                               audience, expected_request_wire, now):
    """Prove original validity without the recipient key; never present a
    delayed receipt as current or as proof of delivered plaintext."""
    envelope = _parse(wire)
    _authenticate(envelope, responder_public)
    observed = envelope["observed_at"]
    if type(now) is not int or not 0 <= observed <= now:
        raise ValueError("unproven historical observation time")
    # Correlation and TTL are proven at the recorded observation moment, so
    # an expired-but-genuine receipt stays verifiable for later delivery.
    result = verify_envelope(wire, issuer_public=issuer_public,
                             responder_public=responder_public, audience=audience,
                             expected_request_wire=expected_request_wire,
                             now=observed)
    return {"observed_at": observed, "fresh": False,
            "recipient": result["recipient"], "operation": result["operation"]}
