"""Trusted content-writer -> signed observe request. Never accept issue text as input."""
from pathlib import Path
import json
import os
import re
import time
from urllib.request import Request, HTTPRedirectHandler, build_opener
from urllib.error import HTTPError

from Crypto.Signature import eddsa
from tools import github_diagnostic_protocol as protocol
from tools.github_diagnostic_transport import ISSUE_URL, REQUEST_MARKER

HEX64 = re.compile(r"[0-9a-f]{64}\Z")
PUBLIC = Path(".github/diagnostic-public.json")
PC_PUBLIC = Path(".github/diagnostic-pc-public.json")
PC_OPERATIONS = frozenset(("palantir_native_entry", "palantir_bundle", "palantir_sync_inventory",
                           protocol.PREPARE_OPERATION, protocol.APPLY_OPERATION))
REQUEST = Path(".github/diagnostic-request.json")


def _object(path):
    with path.open("rb") as stream:
        raw = stream.read(4097)
    if len(raw) > 4096:
        raise ValueError("oversize issuer input")
    return json.loads(raw, object_pairs_hook=protocol._unique_pairs)


def _validate_public(public):
    if (type(public) is not dict
            or set(public) != {"audience", "issuer_public", "responder_public"}
            or any(type(public[k]) is not str or not HEX64.fullmatch(public[k])
                   for k in ("issuer_public", "responder_public"))
            or public["issuer_public"] == public["responder_public"]
            or type(public["audience"]) is not str
            or not protocol._HEX32.fullmatch(public["audience"])):
        raise ValueError("invalid issuer configuration")
    return public


def _pc_target(public, pc_public):
    # The existing pin is the VPS route. Only the fixed PC operations
    # may select another recipient; its signing key stays the same.
    original = _validate_public(public)
    pc = _validate_public(pc_public)
    if (pc["issuer_public"] != original["issuer_public"]
            or pc["audience"] in (original["audience"], protocol.VPS_DIAGNOSTIC_AUDIENCE)
            or pc["responder_public"] == original["responder_public"]):
        raise ValueError("separate PC recipient unproven")
    # Reject an invalid encoded responder key before signing or publication.
    protocol._key(eddsa.import_public_key(bytes.fromhex(pc["responder_public"])), False)
    return pc


def make_request(public, request, seed, now):
    if (type(public) is not dict
            or set(public) != {"audience", "issuer_public", "responder_public"}
            or any(type(public[k]) is not str or not HEX64.fullmatch(public[k])
                   for k in ("issuer_public", "responder_public"))
            or public["issuer_public"] == public["responder_public"]
            or type(seed) is not str or not HEX64.fullmatch(seed)
            or type(request) is not dict):
        raise ValueError("invalid issuer configuration")
    base_fields = set(request) - {protocol.RECIPIENT_FIELD, "bundle_page",
                                  protocol.BUNDLE_ID_FIELD}
    if request.get("operation") == protocol.PREPARE_OPERATION:
        if base_fields != {"request_id", "issued_at", "expires_at", "operation"} | protocol.PREPARE_FIELDS:
            raise ValueError("invalid preparation issuer input")
    elif request.get("operation") == protocol.APPLY_OPERATION:
        if base_fields != {"request_id", "issued_at", "expires_at", "operation"} | protocol.APPLY_FIELDS:
            raise ValueError("invalid application issuer input")
    elif base_fields not in ({"request_id", "issued_at", "expires_at"},
                           {"request_id", "issued_at", "expires_at"} | protocol.OWNER_STATUS_FIELDS,
                           {"request_id", "issued_at", "expires_at", "operation"}):
        raise ValueError("invalid issuer configuration")
    if (protocol.RECIPIENT_FIELD in request
            and (type(request[protocol.RECIPIENT_FIELD]) is not str
                 or not HEX64.fullmatch(request[protocol.RECIPIENT_FIELD]))):
        raise ValueError("invalid issuer configuration")
    if protocol.BUNDLE_ID_FIELD in request:
        if (request.get("operation") != "palantir_bundle"
                or type(request[protocol.BUNDLE_ID_FIELD]) is not str
                or not protocol._HEX32.fullmatch(request[protocol.BUNDLE_ID_FIELD])):
            raise ValueError("invalid issuer configuration")
    if "bundle_page" in request:
        if (request.get("operation") != "palantir_bundle"
                or type(request["bundle_page"]) is not int
                or not 0 <= request["bundle_page"] < protocol.BUNDLE_MAX_PAGES):
            raise ValueError("invalid issuer configuration")
    if "operation" in request and request["operation"] not in (
            "paper_activity", "palantir_box_summary", "palantir_pin_status", "palantir_native_entry",
            "palantir_bundle", "palantir_sync_inventory", protocol.PREPARE_OPERATION, protocol.APPLY_OPERATION):
        raise ValueError("invalid issuer configuration")
    key = eddsa.import_private_key(bytes.fromhex(seed))
    if key.public_key().export_key(format="raw").hex() != public["issuer_public"]:
        raise ValueError("issuer key pin mismatch")
    operation = request.get("operation", "owner_status" if protocol.OWNER_STATUS_FIELDS <= set(request) else "observe")
    payload = dict(request, version=1, operation=operation, audience=public["audience"])
    return protocol.sign_request(payload, issuer_key=key, audience=public["audience"], now=now)


def make_routed_request(public, request, seed, now, *, pc_public=None):
    """Reuse the trusted issuer's separate PC pin for native and sealed bundles."""
    _validate_public(public)
    target = (_pc_target(public, pc_public)
              if type(request) is dict and request.get("operation") in PC_OPERATIONS
              else public)
    return make_request(target, request, seed, now)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError("unexpected GitHub redirect")


class InvalidPublicationCredential(ValueError):
    """Opaque authorization header must be a nonempty visible ASCII string."""


def publish(wire, token):
    if (type(token) is not str or not token
            or any(not 33 <= ord(c) <= 126 for c in token)):
        raise InvalidPublicationCredential("credential missing or malformed")
    body = REQUEST_MARKER + wire.decode("ascii")
    request = Request(ISSUE_URL, data=json.dumps({"body": body}).encode("utf-8"),
                      headers={"Authorization": "Bearer " + token,
                               "Accept": "application/vnd.github+json",
                               "User-Agent": "bybitscanner-diagnostic-issuer",
                               "Content-Type": "application/json",
                               "X-GitHub-Api-Version": "2022-11-28"}, method="POST")
    with build_opener(_NoRedirect()).open(request, timeout=10) as response:
        raw = response.read(65537)
        if response.status != 201 or len(raw) > 65536:
            raise ValueError("publication not proven")
        ack = json.loads(raw)
        if type(ack.get("id")) is not int or ack["id"] <= 0 or ack.get("body") != body:
            raise ValueError("publication acknowledgement mismatch")


def main():
    stage = "ROUTE"
    try:
        if (os.environ.get("GITHUB_REPOSITORY") != "svobodaXXI/BybitScanner"
                or os.environ.get("GITHUB_REF") != "refs/heads/diagnostic-issuer"
                or os.environ.get("GITHUB_EVENT_NAME") != "push"):
            raise ValueError("untrusted issuer route")
        stage = "INPUT"
        public, request = _object(PUBLIC), _object(REQUEST)
        stage = "SEED_FORMAT"
        seed = os.environ.get("DIAGNOSTIC_ISSUER_SEED", "")
        if not HEX64.fullmatch(seed):
            raise ValueError("invalid seed")
        stage = "KEY_PIN"
        key = eddsa.import_private_key(bytes.fromhex(seed))
        if key.public_key().export_key(format="raw").hex() != public.get("issuer_public"):
            raise ValueError("issuer key mismatch")
        stage = "REQUEST_VALIDATION"
        pc_public = None
        if type(request) is dict and request.get("operation") in PC_OPERATIONS:
            stage = "PC_PIN"
            pc_public = _object(PC_PUBLIC)
            stage = "REQUEST_VALIDATION"
        wire = make_routed_request(public, request, seed, int(time.time()),
                                   pc_public=pc_public)
        stage = "PUBLISH"
        publish(wire, os.environ["DIAGNOSTIC_GITHUB_TOKEN"])
        print("SIGNED_OBSERVATION_REQUEST_PUBLISHED")
        return 0
    except InvalidPublicationCredential:
        print("SIGNED_OBSERVATION_REQUEST_BLOCKED stage=TOKEN_FORMAT")
        return 2
    except HTTPError as exc:
        # Numeric HTTP status only. Never log headers, body, URL or exceptions.
        code = exc.code if type(exc.code) is int and 100 <= exc.code <= 599 else 0
        print("SIGNED_OBSERVATION_REQUEST_BLOCKED stage=" + stage + " http=" + str(code))
        return 2
    except Exception:
        print("SIGNED_OBSERVATION_REQUEST_BLOCKED stage=" + stage)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
