"""Offline release-grant issuer for a separately delegated trusted caller.

The caller, not this function, must establish the owner's explicit approval of
the exact PAPER release. A GitHub write, chat text, diagnostic signature or
Telegram message is not that proof. There is deliberately no workflow, network,
credential loader, service, default enablement or release submission here.
"""
from __future__ import annotations

import re

from Crypto.Signature import eddsa

from tools import owner_update_grant as grants


HEX64 = re.compile(r"[0-9a-f]{64}")
PUBLIC_FIELDS = {"audience", "approval_public", "diagnostic_issuer_public",
                 "diagnostic_responder_public"}
APPROVAL_FIELDS = grants.FIELDS - {"version", "audience"}


def make_grant(public, approved, seed, *, now):
    """Sign only the supplied exact approval; never infer or extend authority.

    The protected issuer must supply independent, previously established pins
    and a secret not accessible to the diagnostic issuer or transport. These
    input checks are not a ChatGPT identity/approval attestation.
    """
    if (type(public) is not dict or set(public) != PUBLIC_FIELDS
            or type(approved) is not dict or set(approved) != APPROVAL_FIELDS
            or type(seed) is not str or not HEX64.fullmatch(seed)):
        raise ValueError("invalid delegated release issuer input")
    names = ("approval_public", "diagnostic_issuer_public",
             "diagnostic_responder_public")
    if any(type(public[n]) is not str or not HEX64.fullmatch(public[n])
           for n in names):
        raise ValueError("invalid release issuer pins")
    if len({public[n] for n in names}) != len(names):
        raise ValueError("release and diagnostic pins must be independent")
    key = eddsa.import_private_key(bytes.fromhex(seed))
    if key.public_key().export_key(format="raw").hex() != public["approval_public"]:
        raise ValueError("release issuer key pin mismatch")
    pins = {n: eddsa.import_public_key(bytes.fromhex(public[n])) for n in names}
    payload = dict(approved, version=1, audience=public["audience"])
    wire = grants.sign_grant(payload, approval_key=key,
                             audience=public["audience"], now=now)
    # Reuse the canonical verifier, including distinct key identity, strict
    # action allowlist, UUID, predecessor/target, exact TTL and audience.
    grants.verify_grant(wire, **pins, audience=public["audience"], now=now)
    return wire
