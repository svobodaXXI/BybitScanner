"""Offline durable diagnostic receipts; no service, network or trading DB.

The caller must supply a dedicated, owner-protected directory on a local
filesystem supporting flock, atomic rename and fsync. Never auto-initialize
an absent journal during processing. Expired, settled receipts are retained for seven days before bounded pruning.

Requests that bind a recipient key produce a sealed HPKE envelope receipt;
plaintext responses exist only for legacy V1 requests without a recipient.
Historical verification of either form is performed at the recorded
observation time, never as current fact.
"""
from contextlib import contextmanager
import hashlib
import json
import os
if os.name != "nt":
    import fcntl
from pathlib import Path
import stat

from tools import github_diagnostic_protocol as protocol
from tools import palantir_hpke_envelope as hpke
from tools.github_status_reporter import _save

MAX_ENTRIES = 128
MAX_BUNDLES = 8
MAX_STATE = (MAX_ENTRIES * (4 * protocol.MAX_WIRE + 512)
             + MAX_BUNDLES * protocol.BUNDLE_MAX_PAGES * protocol.BUNDLE_MAX_PAGE
             + 1024)
MAX_DELIVERY = 3
RETENTION_SECONDS = 7 * 86400


def _digest(wire):
    return hashlib.sha256(wire).hexdigest()


def _wire(value):
    if type(value) is not str or not 0 < len(value) <= 2 * protocol.MAX_WIRE:
        raise ValueError("invalid journal wire")
    data = bytes.fromhex(value)
    if data.hex() != value:
        raise ValueError("noncanonical journal wire")
    return data


def verify_historical_response(wire, *, expected_request, issuer_public,
                               responder_public, audience, now):
    """Prove original validity, never present a delayed receipt as current."""
    data = protocol._verify("response", wire, responder_public)
    observed = data.get("observed_at")
    if type(now) is not int or type(observed) is not int or not 0 <= observed <= now:
        raise ValueError("unproven historical observation time")
    snapshot = protocol.verify_response(
        wire, expected_request=expected_request, issuer_public=issuer_public,
        responder_public=responder_public, audience=audience, now=observed)
    return {"observed_at": observed, "fresh": False, "snapshot": snapshot}


def verify_historical_receipt(response, *, request_wire, issuer_public,
                              responder_public, audience, now):
    """Verify a stored receipt at its recorded observation time.

    Sealed envelopes (recipient-bound requests) authenticate without the
    recipient private key; legacy V1 receipts verify as signed responses.
    """
    request = protocol._verify("request", request_wire, issuer_public)
    if protocol.RECIPIENT_FIELD in request:
        return hpke.verify_historical_envelope(
            response, issuer_public=issuer_public,
            responder_public=responder_public, audience=audience,
            expected_request_wire=request_wire, now=now)
    return verify_historical_response(
        response, expected_request=request_wire, issuer_public=issuer_public,
        responder_public=responder_public, audience=audience, now=now)


class DiagnosticJournal:
    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self.path = self.directory / "diagnostic-receipts.json"

    @contextmanager
    def _lock(self):
        fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise ValueError("unprotected journal directory")
            # Lock the stable directory inode, not the replaced state file.
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def initialize(self):
        """Explicit offline provisioning, never called by process/delivery."""
        with self._lock():
            if any(self.directory.iterdir()):
                raise ValueError("journal directory not empty")
            self._save_state({"version": 1, "last_now": 0, "entries": {}})

    def _save_state(self, state):
        _save(self.path, state)

    def _read_state(self):
        info = self.path.lstat()  # missing/corrupt is a hard failure
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & 0o077 or info.st_size > MAX_STATE):
            raise ValueError("unprotected journal state")
        return self.path.read_text(encoding="utf-8")

    def _load(self):
        state = json.loads(self._read_state(), object_pairs_hook=protocol._unique_pairs)
        if (type(state) is not dict
                or set(state) - {"bundles", "apply_block"} != {"version", "last_now", "entries"}
                or type(state["version"]) is not int or state["version"] != 1
                or type(state["last_now"]) is not int or state["last_now"] < 0
                or type(state["entries"]) is not dict
                or len(state["entries"]) > MAX_ENTRIES):
            raise ValueError("invalid journal state")
        for rid, entry in state["entries"].items():
            if (not protocol._HEX32.fullmatch(rid) or type(entry) is not dict
                    or set(entry) - {"prepare_witness"} != {"request", "digest", "response", "delivered", "expires_at"}
                    or type(entry["delivered"]) is not bool
                    or type(entry["expires_at"]) is not int or entry["expires_at"] <= 0
                    or _digest(_wire(entry["request"])) != entry["digest"]):
                raise ValueError("invalid receipt")
            if entry["response"] is not None:
                _wire(entry["response"])
            elif entry["delivered"]:
                raise ValueError("delivery without response")
            witness = entry.get("prepare_witness")
            if "prepare_witness" in entry and (
                    type(witness) is not dict or set(witness) != {"context", "receipt_digest"}
                    or not isinstance(witness["context"], str)
                    or not protocol._HEX64.fullmatch(witness["context"])
                    or entry["response"] is None
                    or witness["receipt_digest"] != _digest(_wire(entry["response"]))):
                raise ValueError("invalid preparation witness")
        if "apply_block" in state and (
                type(state["apply_block"]) is not str
                or not protocol._HEX64.fullmatch(state["apply_block"])):
            raise ValueError("invalid application reservation")
        # Bundle page sets predate sealed receipts in older journals; absent
        # means none. Every page of a set comes from one assembled snapshot.
        state.setdefault("bundles", {})
        bundles = state["bundles"]
        if (type(bundles) is not dict or len(bundles) > MAX_BUNDLES):
            raise ValueError("invalid journal state")
        for bundle_id, bundle_set in bundles.items():
            if (not protocol._HEX32.fullmatch(bundle_id)
                    or type(bundle_set) is not dict
                    or set(bundle_set) != {"digest", "pages", "expires_at",
                                           "recipient", "audience"}
                    or not protocol._HEX64.fullmatch(bundle_set["recipient"])
                    or not protocol._HEX32.fullmatch(bundle_set["audience"])
                    or not protocol._HEX64.fullmatch(bundle_set["digest"])
                    or type(bundle_set["expires_at"]) is not int
                    or bundle_set["expires_at"] <= 0):
                raise ValueError("invalid bundle set")
            if bundle_set["pages"] == []:
                if bundle_set["digest"] != "0" * 64:
                    raise ValueError("invalid bundle reservation")
                continue
            digest = protocol._check_bundle_pages(bundle_set["pages"], bundle_id)
            if digest != bundle_set["digest"]:
                raise ValueError("journal bundle digest mismatch")
            protocol.merge_bundle_pages(bundle_set["pages"])
        return state

    def process(self, wire, *, issuer_public, responder_key, audience, clock, fetch,
                owner_status=None, paper_activity=None, palantir_box_summary=None,
                 palantir_pin_status=None, native_entry=None, sync_inventory=None,
                 prepare_public=None, sync_prepare=None,
                 prepare_context=None, apply_public=None, sync_apply=None):
        """Consume before observation; save signed receipt before returning it."""
        bundle_pages = bundle_set = None
        request = protocol._verify("request", wire, issuer_public)
        protocol._request(request, audience, clock())
        if request["operation"] == "palantir_bundle":
            if any(reader is None for reader in (
                    paper_activity, palantir_box_summary, palantir_pin_status,
                    native_entry)):
                raise ValueError("bundle reader unavailable")
            def collect_pages():
                nonlocal bundle_set
                pages, bundle_set = self._bundle_pages(
                    request, paper_activity=paper_activity,
                    palantir_box_summary=palantir_box_summary,
                    palantir_pin_status=palantir_pin_status,
                    native_entry=native_entry)
                return pages
            bundle_pages = collect_pages
        # A local typed success witness is recorded only with the actual
        # PREPARED response, under the same journal transaction as the sealed
        # receipt. Old receipts are intentionally not upgraded to witnesses.
        witness_context = None
        if request["operation"] == protocol.PREPARE_OPERATION and callable(prepare_context) and callable(sync_prepare):
            original_prepare = sync_prepare
            def wrapped_prepare(target, baseline):
                nonlocal witness_context
                before = prepare_context()
                result = original_prepare(target, baseline)
                if isinstance(before, str) and protocol._HEX64.fullmatch(before):
                    if before != prepare_context():
                        return {"state": "UNPROVEN"}
                    if result == {"state": "PREPARED", "target": target, "baseline": baseline}:
                        witness_context = before
                        return dict(result, owner_context=before)
                return result
            sync_prepare = wrapped_prepare

        def reserve(rid, digest):
            with self._lock():
                state = self._load()
                now = clock()
                request = protocol._verify("request", wire, issuer_public)
                protocol._request(request, audience, now)
                if now < state["last_now"]:
                    raise ValueError("journal clock moved backwards")
                if rid in state["entries"]:
                    return False
                if request["operation"] == protocol.APPLY_OPERATION:
                    # An interrupted or unproven application blocks *new IDs*
                    # as well as replay, including after normal retention.
                    if "apply_block" in state or not callable(prepare_context):
                        return False
                    held = state["entries"].get(request["prepare_request_id"])
                    if (not held or held["digest"] != request["prepare_digest"]
                            or held["response"] is None or held["expires_at"] <= now
                            or held.get("prepare_witness", {}).get("context") != request["owner_context"]
                            or prepare_context() != request["owner_context"]):
                        return False
                    prepared_wire = _wire(held["request"])
                    prepared = protocol._verify("request", prepared_wire, issuer_public)
                    protocol._request(prepared, audience, now)
                    if (prepared["operation"] != protocol.PREPARE_OPERATION
                            or prepared["request_id"] != request["prepare_request_id"]
                            or prepared["recipient"] != request["recipient"]
                            or any(prepared[k] != request[k] for k in ("target", "baseline"))):
                        return False
                    protocol._require_prepare_authority(
                        prepared, prepare_public=prepare_public, issuer_public=issuer_public,
                        responder_public=responder_key.public_key(), sync_prepare=sync_prepare)
                    verify_historical_receipt(
                        _wire(held["response"]), request_wire=prepared_wire, issuer_public=issuer_public,
                        responder_public=responder_key.public_key(), audience=audience, now=now)
                    state["apply_block"] = digest
                # Never prune an undelivered signed receipt. Retain interrupted
                # reservations and acknowledged receipts past expiry; persisted
                # high-water time prevents replay after pruning on clock rollback.
                state["entries"] = {
                    key: entry for key, entry in state["entries"].items()
                    if not ((entry["delivered"] or entry["response"] is None)
                            and now - entry["expires_at"] > RETENTION_SECONDS)
                }
                state["bundles"] = {
                    key: held for key, held in state["bundles"].items()
                    if now - held["expires_at"] <= RETENTION_SECONDS
                }
                if len(state["entries"]) >= MAX_ENTRIES:
                    return False
                state["last_now"] = now
                state["entries"][rid] = {
                    "request": wire.hex(), "digest": digest,
                    "response": None, "delivered": False,
                    "expires_at": request["expires_at"],
                }
                self._save_state(state)
                return True

        reply = protocol.process_request(
            wire, issuer_public=issuer_public, responder_key=responder_key,
            audience=audience, clock=clock, reserve=reserve, fetch=fetch,
            owner_status=owner_status, paper_activity=paper_activity,
            palantir_box_summary=palantir_box_summary,
            palantir_pin_status=palantir_pin_status, native_entry=native_entry,
            bundle_pages=bundle_pages, sync_inventory=sync_inventory,
            prepare_public=prepare_public, sync_prepare=sync_prepare,
            apply_public=apply_public, sync_apply=sync_apply)
        request = protocol._verify("request", wire, issuer_public)
        if protocol.RECIPIENT_FIELD in request:
            # Recipient-bound requests never produce a plaintext receipt: the
            # signed response is sealed for exactly the key the request binds.
            data = protocol._verify("response", reply, responder_key.public_key())
            reply = hpke.seal_response(
                snapshot=data["snapshot"], request=request, request_wire=wire,
                responder_key=responder_key,
                recipient_public=hpke.import_recipient(
                    request[protocol.RECIPIENT_FIELD]),
                audience=audience, observed_at=data["observed_at"])
        verify_historical_receipt(
            reply, request_wire=wire, issuer_public=issuer_public,
            responder_public=responder_key.public_key(), audience=audience,
            now=clock())
        rid = request["request_id"]
        with self._lock():
            state = self._load()
            entry = state["entries"][rid]
            if entry["digest"] != _digest(wire) or entry["response"] is not None:
                raise ValueError("reservation changed")
            entry["response"] = reply.hex()
            if (request["operation"] == protocol.PREPARE_OPERATION
                    and witness_context is not None and data["snapshot"]["state"] == "PREPARED"
                    and data["snapshot"].get("owner_context") == witness_context):
                entry["prepare_witness"] = {"context": witness_context,
                                            "receipt_digest": _digest(reply)}
            if request["operation"] == protocol.APPLY_OPERATION:
                if state.get("apply_block") != _digest(wire):
                    raise ValueError("application reservation changed")
                if data["snapshot"]["state"] in ("APPLIED_STOPPED", "REFUSED_NO_MUTATION"):
                    del state["apply_block"]
            self._save_state(state)
        return reply

    def _bundle_pages(self, request, *, paper_activity, palantir_box_summary,
                      palantir_pin_status, native_entry):
        """One assembled snapshot per signed bundle identity.

        The first request of a bundle assembles and splits the page set; every
        later page request of the same identity answers from those exact pages,
        so sources can never drift between pages. Assembly happens only after
        durable request consumption.
        """
        bundle_id = request[protocol.BUNDLE_ID_FIELD]
        with self._lock():
            state = self._load()
            held = state["bundles"].get(bundle_id)
            recipient = request[protocol.RECIPIENT_FIELD]
            audience = request["audience"]
            if held is not None:
                if (held.get("recipient") != recipient
                        or held.get("audience") != audience):
                    raise ValueError("bundle ownership mismatch")
                if not held["pages"]:
                    raise ValueError("bundle collection already reserved")
                return held["pages"], None
            if len(state["bundles"]) >= MAX_BUNDLES:
                raise ValueError("bundle capacity exceeded")
            reservation = {
                "digest": "0" * 64,
                "pages": [],
                "expires_at": request["expires_at"],
                "recipient": recipient,
                "audience": audience,
            }
            state["bundles"][bundle_id] = reservation
            self._save_state(state)

        bundle = protocol.assemble_bundle(
            paper_activity=paper_activity,
            palantir_box_summary=palantir_box_summary,
            palantir_pin_status=palantir_pin_status,
            native_entry=native_entry)
        pages = protocol.split_bundle(bundle, bundle_id=bundle_id)

        with self._lock():
            state = self._load()
            if state["bundles"].get(bundle_id) != reservation:
                raise ValueError("bundle reservation changed")
            state["bundles"][bundle_id] = {
                "digest": protocol.bundle_digest(bundle),
                "pages": pages,
                "expires_at": request["expires_at"],
                "recipient": recipient,
                "audience": audience,
            }
            self._save_state(state)
            return pages, None

    def deliver_pending(self, *, issuer_public, responder_public, audience, clock, post):
        """Bounded injected transport; post(request, response) must prove ACK.

        A timeout/unknown ACK leaves the exact bytes pending. Repeated POST can
        duplicate transport messages; receiver deduplicates by request/digest.
        No observation or signing occurs in this method.
        """
        with self._lock():
            state = self._load()
            pending = [(rid, _wire(e["request"]), _wire(e["response"]))
                       for rid, e in state["entries"].items()
                       if e["response"] is not None and not e["delivered"]][:MAX_DELIVERY]
        count = 0
        for rid, request, response in pending:
            verify_historical_receipt(
                response, request_wire=request, issuer_public=issuer_public,
                responder_public=responder_public, audience=audience, now=clock())
            if protocol._verify("request", request, issuer_public)["request_id"] != rid:
                raise ValueError("receipt identity mismatch")
            if post(request, response) is not True:
                raise ValueError("delivery acknowledgement unproven")
            with self._lock():
                state = self._load()
                entry = state["entries"][rid]
                if entry["request"] != request.hex() or entry["response"] != response.hex():
                    raise ValueError("receipt changed before ACK")
                entry["delivered"] = True
                self._save_state(state)
            count += 1
        return count


    def run_once(self, *, enabled, issuer_public, responder_key, audience,
                 clock, fetch, transport, owner_status=None, paper_activity=None,
                 palantir_box_summary=None, palantir_pin_status=None, native_entry=None,
                 operations=None, sync_inventory=None,
                 prepare_public=None, sync_prepare=None,
                 prepare_context=None, apply_public=None, sync_apply=None):
        """Drain pending replies first, then consume at most one new request.

        The caller provides the trusted local enable decision and pinned keys.
        No service installation, credential retrieval or trading action.
        """
        if enabled is not True:
            return {"enabled": False, "observed": 0, "delivered": 0}
        protocol._key(issuer_public, False)
        protocol._key(responder_key, True)
        if issuer_public == responder_key.public_key():
            raise ValueError("request and response keys must differ")
        delivery = dict(issuer_public=issuer_public,
                        responder_public=responder_key.public_key(),
                        audience=audience, clock=clock, post=transport.post)
        delivered = self.deliver_pending(**delivery)
        if delivered == MAX_DELIVERY:
            return {"enabled": True, "observed": 0, "delivered": delivered}
        wires = transport.requests(clock())
        if type(wires) is not list or len(wires) > 300:
            raise ValueError("unbounded request batch")
        with self._lock():
            state = self._load()
            consumed = set(state["entries"])
            application_blocked = "apply_block" in state
        for wire in wires:
            try:
                request = protocol._verify("request", wire, issuer_public)
                protocol._request(request, audience, clock())
            except ValueError:
                continue
            if operations is not None and request["operation"] not in operations:
                continue
            if request["operation"] == protocol.PREPARE_OPERATION:
                if operations is None:
                    continue  # explicit mutation allowlist required
                try:
                    protocol._require_prepare_authority(
                        request, prepare_public=prepare_public,
                        issuer_public=issuer_public,
                        responder_public=responder_key.public_key(),
                        sync_prepare=sync_prepare)
                except ValueError:
                    continue
            if request["operation"] == protocol.APPLY_OPERATION:
                if operations is None or application_blocked:
                    continue
                try:
                    protocol._require_apply_authority(
                        request, apply_public=apply_public, prepare_public=prepare_public,
                        issuer_public=issuer_public, responder_public=responder_key.public_key(),
                        sync_apply=sync_apply)
                except ValueError:
                    continue
            if request["request_id"] in consumed:
                continue
            self.process(wire, issuer_public=issuer_public,
                         responder_key=responder_key, audience=audience,
                         clock=clock, fetch=fetch, owner_status=owner_status,
                         paper_activity=paper_activity,
                         palantir_box_summary=palantir_box_summary,
                          palantir_pin_status=palantir_pin_status, native_entry=native_entry,
                         sync_inventory=sync_inventory,
                         prepare_public=prepare_public, sync_prepare=sync_prepare,
                         prepare_context=prepare_context, apply_public=apply_public, sync_apply=sync_apply)
            return {"enabled": True, "observed": 1,
                    "delivered": delivered + self.deliver_pending(**delivery)}
        return {"enabled": True, "observed": 0, "delivered": delivered}
