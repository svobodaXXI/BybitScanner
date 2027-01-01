"""Offline protocol for a single authenticated, public read-only diagnostic.

No polling, service, credentials, key loading, runtime commands or default
network callback. GitHub transport and protected durable reservation are
separate acceptance gates. Observation requests never grant mutation authority. Isolated preparation
requires an independent owner signature and an explicitly supplied executor.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Callable

from Crypto.PublicKey.ECC import EccKey
from Crypto.Signature import eddsa

from tools.github_status_reporter import _safe_snapshot, observe

MAX_WIRE = 4096
MAX_AGE = 300
# Existing VPS recipient is not authorized for the Windows-only operation.
VPS_DIAGNOSTIC_AUDIENCE = "a8d0642430be4f578f86824885f8e370"
_HEX32 = re.compile(r"[0-9a-f]{32}")
_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
_SIGNATURE = re.compile(r"[0-9a-f]{128}")
_REQUEST_FIELDS = {"version", "operation", "audience", "request_id", "issued_at", "expires_at"}
# Optional sealed-response binding: raw X25519 public key of the intended
# recipient. Absent = legacy V1 request; every existing signed request and
# response remains valid.
RECIPIENT_FIELD = "recipient"
PREPARE_OPERATION = "palantir_sync_prepare"
PREPARE_AUTHORIZATION = "prepare_authorization"
PREPARE_FIELDS = {"target", "baseline", PREPARE_AUTHORIZATION}
APPLY_OPERATION = "palantir_sync_apply"
APPLY_AUTHORIZATION = "apply_authorization"
APPLY_FIELDS = {"target", "baseline", "prepare_request_id", "prepare_digest",
                "owner_context", APPLY_AUTHORIZATION}
OWNER_STATUS_FIELDS = {"owner_request_id", "owner_action", "target_sha"}
OWNER_ACTIONS = frozenset(("update", "update-take-closed", "update-and-start", "start",
                          "stop", "telegram-recover", "provision-owner-pc",
                          "github-status-enable", "github-diagnostic-enable"))
EDITOR_ACTIONS = frozenset(("update", "update-take-closed"))
START_ACTIONS = frozenset(("start", "update-and-start"))
OWNER_STATES = frozenset(("FINISHED_OK", "RUNNING", "FAILED", "UNPROVEN"))
OWNER_RESULTS = frozenset(("success", "exit-code", "signal", "core-dump", "timeout",
                          "watchdog", "resources", "start-limit-hit", "oom-kill",
                          "protocol", "exec-condition", "UNKNOWN"))
_OWNER_SHA = re.compile(r"[0-9a-f]{40}")
_RESPONSE_FIELDS = {"version", "operation", "audience", "request_id", "request_digest",
                    "observed_at", "authority", "snapshot"}


def _canonical(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False).encode("ascii")


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate field")
        result[key] = value
    return result


def _key(key: EccKey, private: bool) -> None:
    if (not isinstance(key, EccKey) or key.curve != "Ed25519"
            or key.has_private() != private):
        raise ValueError("invalid trusted key")


def _domain(kind: str, payload: dict) -> bytes:
    return b"BybitScanner-GitHub-Diagnostic-v1/" + kind.encode("ascii") + b"\x00" + _canonical(payload)


def _sign(kind: str, payload: dict, key: EccKey) -> bytes:
    _key(key, True)
    signature = eddsa.new(key, "rfc8032").sign(_domain(kind, payload))
    return _canonical({"payload": payload, "signature": signature.hex()})


def _verify(kind: str, wire: bytes, public_key: EccKey) -> dict:
    _key(public_key, False)
    if type(wire) is not bytes or not 0 < len(wire) <= MAX_WIRE:
        raise ValueError("invalid message size")
    try:
        message = json.loads(wire.decode("ascii"), object_pairs_hook=_unique_pairs)
        if type(message) is not dict or set(message) != {"payload", "signature"}:
            raise ValueError("invalid envelope")
        payload, signature = message["payload"], message["signature"]
        if (type(payload) is not dict or type(signature) is not str
                or not _SIGNATURE.fullmatch(signature)
                or wire != _canonical(message)):
            raise ValueError("invalid envelope")
        eddsa.new(public_key, "rfc8032").verify(
            _domain(kind, payload), bytes.fromhex(signature))
        return payload
    except (ValueError, TypeError, RecursionError, UnicodeError):
        raise ValueError("message authentication failed") from None


def _owner_identity(payload):
    return (type(payload.get("owner_request_id")) is str
            and _HEX32.fullmatch(payload["owner_request_id"]) is not None
            and type(payload.get("owner_action")) is str
            and payload["owner_action"] in OWNER_ACTIONS
            and type(payload.get("target_sha")) is str
            and _OWNER_SHA.fullmatch(payload["target_sha"]) is not None)


def _request(payload: dict, audience: str, now: int) -> None:
    if type(payload) is not dict:
        raise ValueError("invalid diagnostic request")
    operation = payload.get("operation")
    if (operation in ("palantir_native_entry", "palantir_bundle", "palantir_sync_inventory", PREPARE_OPERATION, APPLY_OPERATION)
            and audience == VPS_DIAGNOSTIC_AUDIENCE):
        raise ValueError("separate PC audience required")
    if operation == PREPARE_OPERATION:
        fields = _REQUEST_FIELDS | {RECIPIENT_FIELD} | PREPARE_FIELDS
        if (any(type(payload.get(k)) is not str or not _OWNER_SHA.fullmatch(payload[k])
                for k in ("target", "baseline"))
                or type(payload.get(PREPARE_AUTHORIZATION)) is not str
                or not _SIGNATURE.fullmatch(payload[PREPARE_AUTHORIZATION])):
            raise ValueError("invalid preparation authorization")
    elif operation == APPLY_OPERATION:
        fields = _REQUEST_FIELDS | {RECIPIENT_FIELD} | APPLY_FIELDS
        for key, pattern in (("target", _OWNER_SHA), ("baseline", _OWNER_SHA),
                             ("prepare_request_id", _HEX32), ("prepare_digest", _HEX64),
                             ("owner_context", _HEX64), (APPLY_AUTHORIZATION, _SIGNATURE)):
            if type(payload.get(key)) is not str or not pattern.fullmatch(payload[key]):
                raise ValueError("invalid application authorization")
        if payload["target"] == payload["baseline"] or payload["prepare_request_id"] == payload.get("request_id"):
            raise ValueError("invalid application transition")
    elif operation == "palantir_sync_inventory":
        if RECIPIENT_FIELD not in payload:
            raise ValueError("inventory requires sealed recipient")
        fields = _REQUEST_FIELDS | {RECIPIENT_FIELD}
    elif operation == "palantir_bundle":
        # The full diagnostic bundle is sealed-only, recipient-bound and
        # anchored to one issuer-signed bundle identity.
        if RECIPIENT_FIELD not in payload or BUNDLE_ID_FIELD not in payload:
            raise ValueError("bundle requires recipient and bundle identity")
        fields = _REQUEST_FIELDS | {RECIPIENT_FIELD, BUNDLE_ID_FIELD}
        if "bundle_page" in payload:
            fields = fields | {"bundle_page"}
    elif operation in ("observe", "paper_activity", "palantir_box_summary", "palantir_pin_status", "palantir_native_entry"):
        fields = _REQUEST_FIELDS
    elif operation == "owner_status" and _owner_identity(payload):
        fields = _REQUEST_FIELDS | OWNER_STATUS_FIELDS
    else:
        raise ValueError("invalid diagnostic operation")
    if RECIPIENT_FIELD in payload:
        fields = fields | {RECIPIENT_FIELD}
    if (set(payload) != fields
            or type(payload["version"]) is not int or payload["version"] != 1
            or type(audience) is not str or not _HEX32.fullmatch(audience)
            or payload["audience"] != audience
            or type(payload["request_id"]) is not str
            or not _HEX32.fullmatch(payload["request_id"])
            or (RECIPIENT_FIELD in payload
                and (type(payload[RECIPIENT_FIELD]) is not str
                     or not _HEX64.fullmatch(payload[RECIPIENT_FIELD])))
            or ("bundle_page" in payload
                and (type(payload["bundle_page"]) is not int
                     or not 0 <= payload["bundle_page"] < BUNDLE_MAX_PAGES))
            or (BUNDLE_ID_FIELD in payload
                and (type(payload[BUNDLE_ID_FIELD]) is not str
                     or not _HEX32.fullmatch(payload[BUNDLE_ID_FIELD])))
            or type(now) is not int
            or type(payload["issued_at"]) is not int
            or type(payload["expires_at"]) is not int
            or not 0 <= payload["issued_at"] <= now < payload["expires_at"]
            or not 0 < payload["expires_at"] - payload["issued_at"] <= MAX_AGE):
        raise ValueError("invalid or expired diagnostic request")


def _prepare_message(request):
    return _domain("prepare-authorization", {
        k: v for k, v in request.items() if k != PREPARE_AUTHORIZATION})


def authorize_prepare(payload, *, owner_key, audience, now):
    """Offline independent signature over the exact request, including recipient and TTL."""
    _key(owner_key, True)
    if (type(payload) is not dict or payload.get("operation") != PREPARE_OPERATION
            or PREPARE_AUTHORIZATION in payload):
        raise ValueError("invalid preparation request")
    result = dict(payload, **{PREPARE_AUTHORIZATION: "0" * 128})
    _request(result, audience, now)
    result[PREPARE_AUTHORIZATION] = eddsa.new(owner_key, "rfc8032").sign(
        _prepare_message(result)).hex()
    return result


def _require_prepare_authority(request, *, prepare_public, issuer_public,
                               responder_public, sync_prepare):
    if request["operation"] != PREPARE_OPERATION:
        return
    if not callable(sync_prepare):
        raise ValueError("preparation executor unavailable")
    _key(prepare_public, False)
    if prepare_public in (issuer_public, responder_public):
        raise ValueError("independent preparation authority required")
    try:
        eddsa.new(prepare_public, "rfc8032").verify(
            _prepare_message(request), bytes.fromhex(request[PREPARE_AUTHORIZATION]))
        # Validate recipient before consuming or executing the request.
        from tools.palantir_hpke_envelope import import_recipient
        import_recipient(request[RECIPIENT_FIELD])
    except (ValueError, TypeError):
        raise ValueError("preparation authorization unproven") from None


def _apply_message(request):
    return _domain("apply-authorization", {
        k: v for k, v in request.items() if k != APPLY_AUTHORIZATION})


def authorize_apply(payload, *, owner_key, audience, now):
    """Independent application signature; never signs an arbitrary Git command."""
    _key(owner_key, True)
    if (type(payload) is not dict or payload.get("operation") != APPLY_OPERATION
            or APPLY_AUTHORIZATION in payload):
        raise ValueError("invalid application request")
    result = dict(payload, **{APPLY_AUTHORIZATION: "0" * 128})
    _request(result, audience, now)
    result[APPLY_AUTHORIZATION] = eddsa.new(owner_key, "rfc8032").sign(
        _apply_message(result)).hex()
    return result


def _require_apply_authority(request, *, apply_public, prepare_public, issuer_public,
                             responder_public, sync_apply):
    if request["operation"] != APPLY_OPERATION:
        return
    if not callable(sync_apply):
        raise ValueError("application executor unavailable")
    _key(apply_public, False)
    _key(prepare_public, False)
    if apply_public in (prepare_public, issuer_public, responder_public):
        raise ValueError("independent application authority required")
    try:
        eddsa.new(apply_public, "rfc8032").verify(
            _apply_message(request), bytes.fromhex(request[APPLY_AUTHORIZATION]))
        from tools.palantir_hpke_envelope import import_recipient
        import_recipient(request[RECIPIENT_FIELD])
    except (ValueError, TypeError):
        raise ValueError("application authorization unproven") from None


def _receipt_authority(request):
    return {PREPARE_OPERATION: "PREPARATION_ONLY",
            APPLY_OPERATION: "APPLICATION_ONLY"}.get(request["operation"], "OBSERVATION_ONLY")


def _safe_apply_snapshot(snapshot, request):
    if type(snapshot) is dict and snapshot in ({"state": "UNPROVEN"}, {"state": "REFUSED_NO_MUTATION"}):
        return snapshot
    expected = {"state": "APPLIED_STOPPED", "target": request["target"],
                "baseline": request["baseline"]}
    if type(snapshot) is not dict or snapshot != expected:
        raise ValueError("unproven application result")
    return expected


def _safe_prepare_snapshot(snapshot, request):
    if type(snapshot) is dict and snapshot == {"state": "UNPROVEN"}:
        return snapshot
    expected = {"state": "PREPARED", "target": request["target"],
                "baseline": request["baseline"]}
    if type(snapshot) is dict and "owner_context" in snapshot:
        context = snapshot["owner_context"]
        if type(context) is not str or not _HEX64.fullmatch(context):
            raise ValueError("unproven preparation owner context")
        expected["owner_context"] = context
    if type(snapshot) is not dict or snapshot != expected:
        raise ValueError("unproven preparation result")
    return expected


def _safe_owner_snapshot(raw, request):
    fields = OWNER_STATUS_FIELDS | {"state", "result", "exit_code", "postcheck"}
    if (type(raw) is not dict or set(raw) not in (fields, fields | {"blocker_code"})
            or not _owner_identity(raw)
            or any(raw[k] != request[k] for k in OWNER_STATUS_FIELDS)
            or type(raw["state"]) is not str or raw["state"] not in OWNER_STATES
            or type(raw["result"]) is not str or raw["result"] not in OWNER_RESULTS
            or (raw["exit_code"] is not None and
                (type(raw["exit_code"]) is not int or not 0 <= raw["exit_code"] <= 255))
            or type(raw["postcheck"]) is not str):
        raise ValueError("unsafe owner outcome")
    state, result, code, postcheck = (raw[k] for k in ("state", "result", "exit_code", "postcheck"))
    if "blocker_code" in raw and not (
            raw["blocker_code"] == "NATURAL_DRAIN_INCOMPLETE"
            and state == "FAILED" and result == "exit-code" and code == 2
            and raw["owner_action"] in ("update", "update-and-start")):
        raise ValueError("owner blocker inconsistent")
    if state == "UNPROVEN" and (result != "UNKNOWN" or code is not None):
        raise ValueError("unproven owner outcome")
    if state == "RUNNING" and code is not None:
        raise ValueError("running owner outcome has no final exit")
    if state == "FINISHED_OK" and (result != "success" or code != 0):
        raise ValueError("owner success unproven")
    # Old signed START receipts remain readable in the durable journal.
    # NOT_APPLICABLE is historical lifecycle evidence only, never PAPER proof.
    expected = ({"VERIFIED_EDITOR_ONLY", "BLOCKED"} if state == "FINISHED_OK"
                and raw["owner_action"] in EDITOR_ACTIONS else
                {"VERIFIED_PAPER_READY", "VERIFIED_PAPER_CORE_ONLY", "BLOCKED", "NOT_APPLICABLE"}
                if state == "FINISHED_OK" and raw["owner_action"] in START_ACTIONS else
                {"NOT_APPLICABLE"} if state == "FINISHED_OK" else {"NOT_RUN"})
    if postcheck not in expected:
        raise ValueError("owner postcheck inconsistent")
    return raw


ACTIVITY_WINDOW_MS = 3_600_000
ACTIVITY_SAMPLE_LIMIT = 2000
_ACTIVITY_COUNTS = frozenset((
    "paper_auto_allow", "paper_auto_wait", "paper_auto_other",
    "wait_portfolio_cap", "wait_reentry", "wait_symbol_owned",
    "last_attempt_trade_unproven", "approved_candidates",
    "working_entry_limits", "entries", "open_positions",
))
_ACTIVITY_FIELDS = _ACTIVITY_COUNTS | {
    "state", "build_sha", "since_ms", "until_ms", "sample_count", "truncated",
}


NATIVE_STAGE_SAMPLE_LIMIT = 120
NATIVE_STAGE_COUNTS = frozenset((
    "pool_pass", "selector_exception", "eligible", "selected",
    "context_unavailable", "host_or_promotion_unproven", "cursor_ready",
    "window_ready", "window_unproven", "window_ack_warmup", "window_stale",
    "window_empty_tape", "boundary_trigger_absent", "fixed_trigger_absent",
    "boundary_trigger_input_unproven", "boundary_trigger_book_unproven",
    "boundary_trigger_crossing_absent", "boundary_trigger_acceleration_absent",
    "actionable", "pool_exception", "boundary_rest_attempt",
    "boundary_join_unproven", "boundary_owner_notified",
    "boundary_owner_committed", "boundary_owner_refused",
    "boundary_owner_outcome_unproven", "boundary_owner_exception",
))


def _safe_native_stages(raw, activity):
    # Fixed counters only. UNKNOWN never means an observed zero.
    if type(raw) is dict and raw == {"state": "UNKNOWN"}:
        return raw
    if (type(raw) is not dict
            or set(raw) != {"state", "since_ms", "until_ms", "sample_count", "counts"}
            or raw["state"] != "OBSERVED"
            or type(raw["since_ms"]) is not int or type(raw["until_ms"]) is not int
            or not activity["since_ms"] <= raw["since_ms"] < raw["until_ms"] <= activity["until_ms"]
            or type(raw["sample_count"]) is not int
            or not 1 <= raw["sample_count"] <= NATIVE_STAGE_SAMPLE_LIMIT
            or type(raw["counts"]) is not dict or set(raw["counts"]) != NATIVE_STAGE_COUNTS
            or any(type(v) is not int or not 0 <= v <= 100_000
                   for v in raw["counts"].values())):
        raise ValueError("unsafe native stage snapshot")
    return raw


def _safe_paper_activity(raw, request, observed_at):
    # No raw facts, amounts, identifiers, arbitrary query or partial unknown
    # counters may leave the public transport. UNKNOWN is deliberately not zero.
    if type(raw) is dict and raw == {"state": "UNKNOWN"}:
        return raw
    if (type(raw) is not dict
            or set(raw) not in (_ACTIVITY_FIELDS, _ACTIVITY_FIELDS | {"native_stages"})
            or raw["state"] != "OBSERVED"
            or type(raw["build_sha"]) is not str
            or not _OWNER_SHA.fullmatch(raw["build_sha"])
            or type(raw["since_ms"]) is not int or type(raw["until_ms"]) is not int
            or not 0 <= raw["since_ms"] < raw["until_ms"]
            or raw["until_ms"] - raw["since_ms"] != ACTIVITY_WINDOW_MS
            or not request["issued_at"] * 1000 <= raw["until_ms"] <= observed_at * 1000
            or type(raw["sample_count"]) is not int
            or not 0 <= raw["sample_count"] <= ACTIVITY_SAMPLE_LIMIT
            or type(raw["truncated"]) is not bool
            or (raw["truncated"] and raw["sample_count"] != ACTIVITY_SAMPLE_LIMIT)
            or any(type(raw[k]) is not int or not 0 <= raw[k] <= 100_000
                   for k in _ACTIVITY_COUNTS)):
        raise ValueError("unsafe PAPER activity snapshot")
    if (sum(raw[k] for k in ("paper_auto_allow", "paper_auto_wait", "paper_auto_other"))
            > raw["sample_count"]
            or sum(raw[k] for k in ("wait_portfolio_cap", "wait_reentry", "wait_symbol_owned"))
            > raw["paper_auto_wait"]
            or raw["last_attempt_trade_unproven"] > raw["wait_reentry"]):
        raise ValueError("inconsistent PAPER activity counts")
    if "native_stages" in raw:
        _safe_native_stages(raw["native_stages"], raw)
    return raw


def _safe_palantir_box_summary(raw):
    """Public aggregate only: no candidate identifiers or raw fields."""
    if type(raw) is dict and raw == {"state": "UNKNOWN"}:
        return raw
    expected = {"state", "pattern", "scanned_all_patterns", "counts", "admission"}
    if (type(raw) is not dict or set(raw) != expected
            or raw["state"] != "OBSERVED" or raw["pattern"] != "IKIGAI_BOX"
            or type(raw["scanned_all_patterns"]) is not int or not 0 <= raw["scanned_all_patterns"] <= 2000
            or type(raw["counts"]) is not dict or len(raw["counts"]) > 16):
        raise ValueError("unsafe Palantir summary")
    total = 0
    for status, count in raw["counts"].items():
        if (type(status) is not str or re.fullmatch(r"[A-Z][A-Z0-9_]{0,47}", status) is None
                or type(count) is not int or not 1 <= count <= 2000):
            raise ValueError("unsafe Palantir status count")
        total += count
    if total > raw["scanned_all_patterns"]:
        raise ValueError("inconsistent Palantir summary")
    admission = raw["admission"]
    if (type(admission) is not dict
            or set(admission) != {"scope", "sample_count", "truncated", "wait_reasons"}
            or admission["scope"] != "IKIGAI_BOX_ALL_MODES_SAMPLED_PAPER_AUTO_WAIT"
            or type(admission["sample_count"]) is not int
            or not 0 <= admission["sample_count"] <= 1000
            or type(admission["truncated"]) is not bool
            or type(admission["wait_reasons"]) is not dict
            or not set(admission["wait_reasons"]) <= {
                "PORTFOLIO_AGGREGATE_CAP", "REENTRY_THESIS_UNPROVEN", "SYMBOL_OWNED"}
            or any(type(n) is not int or n < 1 for n in admission["wait_reasons"].values())
            or sum(admission["wait_reasons"].values()) > admission["sample_count"]):
        raise ValueError("unsafe Palantir admission aggregate")
    return raw


def _safe_pin_status(raw):
    """Existing release-pin verdict only; never expose paths or configuration."""
    if (type(raw) is not dict or set(raw) != {"state"}
            or type(raw["state"]) is not str
            or raw["state"] not in ("MATCHED", "MISMATCH", "DISABLED", "UNCONFIGURED", "UNPROVEN")):
        raise ValueError("unsafe diagnostic pin status")
    return raw


# Fixed public counters only; unknown reason codes are aggregated, never published.
NATIVE_ENTRY_REASONS = NATIVE_STAGE_COUNTS | frozenset((
    "selector_ids", "activity_live_sparse", "activity_live_fresh", "activity_probe",
    "activity_sparse", "cursor_frames_or_tape_unproven", "detail_window_stale_tape",
    "event_wakeup",
))
NATIVE_QUOTE_REASONS = frozenset("commit_quote_" + suffix for suffix in (
    "account", "receipt_clock", "fresh_receipt", "direction", "impulse", "neckline",
    "geometry", "geometry_mismatch", "book_unavailable", "book_clock", "book_boundary",
    "tick", "rr", "protective_loss", "protection_unproven", "ready_epoch",
)) | {"commit_reservation_quote_unproven"}


# Full bounded diagnostic bundle from the existing read-only sources. Every
# source appears exactly once across pages; pages never split a source and
# never truncate, so an over-limit source fails closed instead of degrading.
# One page must fit the sealed-envelope plaintext bound (envelope wrapper
# plus AES-GCM/HPKE overhead stay within MAX_WIRE and the journal state).
# All pages of one bundle share the issuer-signed bundle_id and the digest
# of the single assembled snapshot, so pages from different observations or
# different bundles can never be merged.
BUNDLE_SOURCES = ("paper_activity", "palantir_box_summary",
                  "palantir_pin_status", "palantir_native_entry")
BUNDLE_MAX_PAGES = 8
BUNDLE_MAX_PAGE = 1664
BUNDLE_ID_FIELD = "bundle_id"
_BUNDLE_PAGE_FIELDS = {"version", "bundle", "page", "total", "sources"}
_HEX64_FULL = re.compile(r"[0-9a-f]{64}\Z")


def assemble_bundle(*, paper_activity=None, palantir_box_summary=None,
                    palantir_pin_status=None, native_entry=None):
    """Collect each existing source exactly once; readers stay unvalidated
    here because paper/native snapshots are request- and time-bound."""
    readers = (paper_activity, palantir_box_summary, palantir_pin_status,
               native_entry)
    if any(reader is None for reader in readers):
        raise ValueError("bundle reader unavailable")
    sources = {}
    for name, reader in zip(BUNDLE_SOURCES, readers):
        sources[name] = reader()
    return {"version": 1, "sources": sources}


def bundle_digest(bundle) -> str:
    """The signed identity of one assembled snapshot, shared by all pages."""
    if (type(bundle) is not dict or set(bundle) != {"version", "sources"}
            or bundle["version"] != 1):
        raise ValueError("invalid diagnostic bundle")
    return hashlib.sha256(_canonical(bundle)).hexdigest()


def _check_bundle_pages(pages, bundle_id):
    """Structural consistency of one page set; per-source validation happens
    separately with request and observation context."""
    if (not _HEX32.fullmatch(bundle_id) or type(pages) is not list
            or not 1 <= len(pages) <= BUNDLE_MAX_PAGES):
        raise ValueError("invalid bundle pages")
    digest = None
    for index, page in enumerate(pages):
        if (type(page) is not dict or set(page) != _BUNDLE_PAGE_FIELDS
                or page["version"] != 1
                or type(page["bundle"]) is not dict
                or set(page["bundle"]) != {"id", "digest"}
                or not _HEX32.fullmatch(page["bundle"]["id"])
                or not _HEX64_FULL.fullmatch(page["bundle"]["digest"])
                or page["bundle"]["id"] != bundle_id
                or type(page["page"]) is not int or type(page["total"]) is not int
                or not 0 <= page["page"] < page["total"] <= BUNDLE_MAX_PAGES
                or page["total"] != len(pages) or page["page"] != index
                or type(page["sources"]) is not dict or not page["sources"]
                or any(name not in BUNDLE_SOURCES for name in page["sources"])
                or len(_canonical(page)) > BUNDLE_MAX_PAGE):
            raise ValueError("invalid bundle pages")
        if digest is None:
            digest = page["bundle"]["digest"]
        elif page["bundle"]["digest"] != digest:
            raise ValueError("inconsistent bundle digest")
    return digest


def split_bundle(bundle, *, bundle_id):
    """Whole-source greedy paging of ONE snapshot under a signed bundle id."""
    if not _HEX32.fullmatch(bundle_id):
        raise ValueError("invalid bundle identity")
    if (type(bundle.get("sources")) is not dict
            or set(bundle["sources"]) != set(BUNDLE_SOURCES)):
        raise ValueError("invalid diagnostic bundle")
    digest = bundle_digest(bundle)
    skeleton = len('{"bundle":{"id":"%s","digest":"%s"},"page":0,"sources":{},"total":0,"version":1}'
                   % ("a" * 32, "a" * 64))
    pages, current = [], {}
    current_len = skeleton
    for name in BUNDLE_SOURCES:
        entry_len = len(_canonical({name: bundle["sources"][name]})) - 2
        if skeleton + entry_len > BUNDLE_MAX_PAGE:
            raise ValueError("diagnostic source exceeds page bound")
        if current and current_len + entry_len + 1 > BUNDLE_MAX_PAGE:
            pages.append(current)
            current = {}
            current_len = skeleton
        current[name] = bundle["sources"][name]
        current_len += entry_len + (1 if len(current) > 1 else 0)
    if current:
        pages.append(current)
    total = len(pages)
    if not 1 <= total <= BUNDLE_MAX_PAGES:
        raise ValueError("diagnostic bundle exceeds page bound")
    return [{"version": 1, "bundle": {"id": bundle_id, "digest": digest},
             "page": index, "total": total, "sources": sources}
            for index, sources in enumerate(pages)]


def merge_bundle_pages(pages):
    """Reconstruct the full bundle; mixing sets or observations fails closed."""
    if (type(pages) is not list or not 1 <= len(pages) <= BUNDLE_MAX_PAGES
            or any(type(page) is not dict for page in pages)):
        raise ValueError("invalid bundle pages")
    merged, seen_pages, total, identity = {}, set(), None, None
    for page in pages:
        if (set(page) != _BUNDLE_PAGE_FIELDS or page["version"] != 1
                or type(page["bundle"]) is not dict
                or set(page["bundle"]) != {"id", "digest"}
                or not _HEX32.fullmatch(page["bundle"]["id"])
                or not _HEX64_FULL.fullmatch(page["bundle"]["digest"])
                or type(page["page"]) is not int or type(page["total"]) is not int
                or not 0 <= page["page"] < page["total"] <= BUNDLE_MAX_PAGES
                or type(page["sources"]) is not dict or not page["sources"]):
            raise ValueError("invalid bundle page")
        if total is None:
            total, identity = page["total"], dict(page["bundle"])
        elif page["total"] != total or page["bundle"] != identity:
            raise ValueError("inconsistent bundle identity")
        if page["page"] in seen_pages:
            raise ValueError("duplicate bundle page")
        seen_pages.add(page["page"])
        for name, snapshot in page["sources"].items():
            if name not in BUNDLE_SOURCES or name in merged:
                raise ValueError("duplicated or unknown bundle source")
            merged[name] = snapshot
    if seen_pages != set(range(total)) or set(merged) != set(BUNDLE_SOURCES):
        raise ValueError("incomplete diagnostic bundle")
    bundle = {"version": 1,
              "sources": {name: merged[name] for name in BUNDLE_SOURCES}}
    if bundle_digest(bundle) != identity["digest"]:
        raise ValueError("bundle digest mismatch")
    return {**bundle, "bundle": identity}


def _safe_bundle_page(raw, request, observed_at):
    """Validate one bundle page through the existing per-source validators."""
    if (type(raw) is not dict or set(raw) != _BUNDLE_PAGE_FIELDS
            or raw["version"] != 1
            or type(raw["bundle"]) is not dict
            or set(raw["bundle"]) != {"id", "digest"}
            or raw["bundle"].get("id") != request.get(BUNDLE_ID_FIELD)
            or not _HEX64_FULL.fullmatch(raw["bundle"].get("digest", ""))
            or type(raw["page"]) is not int or type(raw["total"]) is not int
            or not 0 <= raw["page"] < raw["total"] <= BUNDLE_MAX_PAGES
            or type(raw["sources"]) is not dict or not raw["sources"]
            or any(name not in BUNDLE_SOURCES for name in raw["sources"])
            or len(_canonical(raw)) > BUNDLE_MAX_PAGE):
        raise ValueError("unsafe bundle page")
    for name, snapshot in raw["sources"].items():
        if name == "paper_activity":
            _safe_paper_activity(snapshot, request, observed_at)
        elif name == "palantir_box_summary":
            _safe_palantir_box_summary(snapshot)
        elif name == "palantir_pin_status":
            _safe_pin_status(snapshot)
        else:
            _safe_native_entry(snapshot, observed_at)
    return raw


def _safe_native_entry(raw, observed_at):
    if type(raw) is dict and raw == {"state": "UNKNOWN"}:
        return raw
    fields = {"state", "build_sha", "start_ms", "end_ms", "completed_intervals",
              "gaps", "top_counts", "boundary_counts", "other_top_count",
              "other_boundary_count", "unattributed", "limited"}
    if (type(raw) is not dict or set(raw) != fields or raw["state"] != "OBSERVED"
            or type(raw["build_sha"]) is not str or not _OWNER_SHA.fullmatch(raw["build_sha"])
            or type(observed_at) is not int
            or type(raw["start_ms"]) is not int or type(raw["end_ms"]) is not int
            or not 0 <= raw["start_ms"] < raw["end_ms"] <= observed_at * 1000 + 999
            or observed_at * 1000 - raw["end_ms"] > 300_000
            or type(raw["completed_intervals"]) is not int or not 1 <= raw["completed_intervals"] <= 100_000
            or type(raw["limited"]) is not bool):
        raise ValueError("unsafe native entry snapshot")
    for key in ("gaps", "other_top_count", "other_boundary_count", "unattributed"):
        if type(raw[key]) is not int or not 0 <= raw[key] <= 10_000_000:
            raise ValueError("unsafe native entry count")
    for field, allowed in (("top_counts", NATIVE_ENTRY_REASONS), ("boundary_counts", NATIVE_QUOTE_REASONS)):
        counts = raw[field]
        if (type(counts) is not dict or not set(counts) <= allowed
                or any(type(n) is not int or not 1 <= n <= 10_000_000 for n in counts.values())):
            raise ValueError("unsafe native entry reasons")
    return raw


def _safe_sync_inventory(raw):
    """Bounded first-page Git summary; never a complete sync inventory."""
    if type(raw) is dict and raw == {"state": "UNPROVEN"}:
        return raw
    fields = {"state", "head", "stable_cached", "tracked_dirty", "untracked",
              "worktrees", "stashes", "truncated"}
    if (type(raw) is not dict or set(raw) != fields
            or raw["state"] != "OBSERVED"
            or any(type(raw[k]) is not str or not _OWNER_SHA.fullmatch(raw[k])
                   for k in ("head", "stable_cached"))
            or any(type(raw[k]) is not int or not 0 <= raw[k] <= 1000000
                   for k in ("tracked_dirty", "untracked", "worktrees", "stashes"))
            or raw["worktrees"] < 1
            or raw["truncated"] is not True):
        raise ValueError("unsafe Git inventory summary")
    return raw


def _safe_reply(snapshot, request, observed_at=None):
    if request["operation"] == APPLY_OPERATION:
        return _safe_apply_snapshot(snapshot, request)
    if request["operation"] == PREPARE_OPERATION:
        return _safe_prepare_snapshot(snapshot, request)
    if request["operation"] == "palantir_sync_inventory":
        return _safe_sync_inventory(snapshot)
    if request["operation"] == "observe":
        return _safe_snapshot(snapshot)
    if request["operation"] == "paper_activity":
        return _safe_paper_activity(snapshot, request, observed_at)
    if request["operation"] == "palantir_box_summary":
        return _safe_palantir_box_summary(snapshot)
    if request["operation"] == "palantir_pin_status":
        return _safe_pin_status(snapshot)
    if request["operation"] == "palantir_native_entry":
        return _safe_native_entry(snapshot, observed_at)
    if request["operation"] == "palantir_bundle":
        return _safe_bundle_page(snapshot, request, observed_at)
    return _safe_owner_snapshot(snapshot, request)


def sign_request(payload: dict, *, issuer_key: EccKey, audience: str, now: int) -> bytes:
    """For a separately trusted issuer; never the Github Issues PAT."""
    _request(payload, audience, now)
    return _sign("request", payload, issuer_key)


def process_request(wire: bytes, *, issuer_public: EccKey, responder_key: EccKey,
                    audience: str, clock: Callable[[], int],
                    reserve: Callable[[str, str], bool], fetch: Callable[[str], dict],
                    owner_status=None, paper_activity=None, palantir_box_summary=None,
                    palantir_pin_status=None, native_entry=None,
                    bundle_pages=None, sync_inventory=None,
                    prepare_public=None, sync_prepare=None,
                    apply_public=None, sync_apply=None) -> bytes:
    """Verify before even reading a local API. No automatic runtime action.

    reserve must atomically/durably consume the ID+digest (including across
    reboots) or return False. This prototype deliberately does not supply a
    production reservation implementation. A consumed request is not replayed
    after failure; production delivery must use its separately durable receipt.

    For palantir_bundle the caller may supply a persisted page set from one
    assembled snapshot; without it a single snapshot is assembled here.
    """
    _key(issuer_public, False)
    _key(responder_key, True)
    if issuer_public == responder_key.public_key():
        raise ValueError("request and response keys must differ")
    request = _verify("request", wire, issuer_public)
    _request(request, audience, clock())
    _require_prepare_authority(request, prepare_public=prepare_public,
                               issuer_public=issuer_public,
                               responder_public=responder_key.public_key(),
                               sync_prepare=sync_prepare)
    _require_apply_authority(request, apply_public=apply_public,
                             prepare_public=prepare_public, issuer_public=issuer_public,
                             responder_public=responder_key.public_key(), sync_apply=sync_apply)
    digest = hashlib.sha256(wire).hexdigest()
    if reserve(request["request_id"], digest) is not True:
        raise ValueError("request already consumed or reservation unproven")
    if request["operation"] == PREPARE_OPERATION:
        _request(request, audience, clock())
        snapshot = _safe_prepare_snapshot(
            sync_prepare(request["target"], request["baseline"]), request)
    elif request["operation"] == APPLY_OPERATION:
        _request(request, audience, clock())
        snapshot = _safe_apply_snapshot(sync_apply(request), request)
    elif request["operation"] == "observe":
        snapshot = _safe_snapshot(observe(fetch))
    elif request["operation"] == "paper_activity":
        if paper_activity is None:
            raise ValueError("PAPER activity reader unavailable")
        snapshot = paper_activity()
    elif request["operation"] == "palantir_box_summary":
        if palantir_box_summary is None:
            raise ValueError("Palantir reader unavailable")
        snapshot = _safe_palantir_box_summary(palantir_box_summary())
    elif request["operation"] == "palantir_pin_status":
        if palantir_pin_status is None:
            raise ValueError("diagnostic pin reader unavailable")
        snapshot = _safe_pin_status(palantir_pin_status())
    elif request["operation"] == "palantir_native_entry":
        if native_entry is None:
            raise ValueError("native entry reader unavailable")
        snapshot = native_entry()
    elif request["operation"] == "palantir_sync_inventory":
        if sync_inventory is None:
            raise ValueError("Git inventory reader unavailable")
        snapshot = _safe_sync_inventory(sync_inventory())
    elif request["operation"] == "palantir_bundle":
        if any(reader is None for reader in (
                paper_activity, palantir_box_summary, palantir_pin_status,
                native_entry)):
            raise ValueError("bundle reader unavailable")
        if callable(bundle_pages):
            bundle_pages = bundle_pages()
        if bundle_pages is None:
            # Single-shot use assembles one snapshot; the journal supplies a
            # persisted page set so every page comes from one observation.
            bundle = assemble_bundle(
                paper_activity=lambda: paper_activity(),
                palantir_box_summary=lambda: palantir_box_summary(),
                palantir_pin_status=lambda: palantir_pin_status(),
                native_entry=lambda: native_entry())
            bundle_pages = split_bundle(bundle,
                                        bundle_id=request[BUNDLE_ID_FIELD])
        else:
            _check_bundle_pages(bundle_pages, request[BUNDLE_ID_FIELD])
        page = request.get("bundle_page", 0)
        if page >= len(bundle_pages):
            raise ValueError("bundle page unproven")
        snapshot = bundle_pages[page]
    else:
        if owner_status is None:
            raise ValueError("owner status reader unavailable")
        snapshot = _safe_owner_snapshot(owner_status(
            request["owner_request_id"], request["owner_action"], request["target_sha"]), request)
    observed_at = clock()
    _request(request, audience, observed_at)
    if request["operation"] == "paper_activity":
        snapshot = _safe_paper_activity(snapshot, request, observed_at)
    if request["operation"] == "palantir_native_entry":
        snapshot = _safe_native_entry(snapshot, observed_at)
    if request["operation"] == "palantir_bundle":
        snapshot = _safe_bundle_page(snapshot, request, observed_at)
    payload = {
        "version": 1, "operation": request["operation"], "audience": audience,
        "request_id": request["request_id"], "request_digest": digest,
        "observed_at": observed_at, "authority": _receipt_authority(request),
        "snapshot": snapshot,
    }
    return _sign("response", payload, responder_key)


def verify_response(wire: bytes, *, expected_request: bytes, issuer_public: EccKey,
                    responder_public: EccKey, audience: str, now: int) -> dict:
    """Authenticate a response for one outstanding, still-valid request."""
    if issuer_public == responder_public:
        raise ValueError("request and response keys must differ")
    request = _verify("request", expected_request, issuer_public)
    _request(request, audience, now)
    if RECIPIENT_FIELD in request:
        # Recipient-bound answers exist only as sealed HPKE envelopes; a
        # plaintext response is never accepted for them at protocol level.
        raise ValueError("recipient-bound request requires sealed envelope")
    data = _verify("response", wire, responder_public)
    if (set(data) != _RESPONSE_FIELDS
            or type(data["version"]) is not int or data["version"] != 1
            or data["operation"] != request["operation"] or data["authority"] != _receipt_authority(request)
            or data["audience"] != audience or data["request_id"] != request["request_id"]
            or data["request_digest"] != hashlib.sha256(expected_request).hexdigest()
            or type(data["observed_at"]) is not int
            or not request["issued_at"] <= data["observed_at"] <= now):
        raise ValueError("response correlation unproven")
    return _safe_reply(data["snapshot"], request, data["observed_at"])
