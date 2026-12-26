"""No live APIs, token files, GitHub service or host mutations."""
import json

import pytest
from Crypto.PublicKey import ECC

from tools import github_diagnostic_protocol as protocol
from tests.test_github_status_reporter import status_payload

NOW = 1_800_000_000
AUDIENCE = "a" * 32


@pytest.fixture
def context():
    issuer = ECC.generate(curve="Ed25519")
    responder = ECC.generate(curve="Ed25519")
    payload = {"version": 1, "operation": "observe", "audience": AUDIENCE,
               "request_id": "b" * 32, "issued_at": NOW - 1, "expires_at": NOW + 60}
    wire = protocol.sign_request(payload, issuer_key=issuer, audience=AUDIENCE, now=NOW)
    claims, reads = {}, []
    source = status_payload()
    def reserve(rid, digest):
        if rid in claims:
            return False
        claims[rid] = digest
        return True
    def fetch(url):
        reads.append(url)
        return source[url]
    kwargs = dict(issuer_public=issuer.public_key(), responder_key=responder,
                  audience=AUDIENCE, clock=lambda: NOW, reserve=reserve, fetch=fetch)
    verify = dict(expected_request=wire, issuer_public=issuer.public_key(),
                  responder_public=responder.public_key(), audience=AUDIENCE, now=NOW)
    return payload, wire, kwargs, verify, issuer, responder, claims, reads


def test_signed_roundtrip_reuses_public_observer_and_correlates(context):
    _, wire, kw, verify, _, _, claims, reads = context
    result = protocol.process_request(wire, **kw)
    assert len(claims) == 1 and len(reads) == 7
    observed = protocol.verify_response(result, **verify)
    assert observed["position_count"] == 1
    assert observed["assessment"] == "ATTENTION"
    assert b"SECRETUSDT" not in result and b"PRIVATE" not in result
    with pytest.raises(ValueError):
        protocol.process_request(wire, **kw)
    assert len(reads) == 7


@pytest.mark.parametrize("defect", ["forge", "edit", "unknown_action", "extra_field",
                                    "wrong_audience", "expired", "future", "duplicate",
                                    "oversize", "wrong_key", "unproven_reservation"])
def test_refusal_precedes_any_observation(context, defect):
    payload, wire, kw, _, issuer, responder, _, reads = context
    if defect == "forge":
        wire = protocol._sign("request", payload, ECC.generate(curve="Ed25519"))
    elif defect == "edit":
        wire = wire.replace(b'"observe"', b'"update"')
    elif defect == "unknown_action":
        wire = protocol._sign("request", {**payload, "operation": "start"}, issuer)
    elif defect == "extra_field":
        wire = protocol._sign("request", {**payload, "command": "forbidden"}, issuer)
    elif defect == "wrong_audience":
        kw["audience"] = "c" * 32
    elif defect == "expired":
        kw["clock"] = lambda: NOW + 60
    elif defect == "future":
        kw["clock"] = lambda: NOW - 2
    elif defect == "duplicate":
        wire = wire.replace(b'"version":1', b'"version":1,"version":1')
    elif defect == "oversize":
        wire = b"x" * (protocol.MAX_WIRE + 1)
    elif defect == "wrong_key":
        kw["responder_key"] = issuer
    elif defect == "unproven_reservation":
        kw["reserve"] = lambda *_: False
    with pytest.raises(ValueError):
        protocol.process_request(wire, **kw)
    assert reads == []


def test_edited_forged_stale_and_cross_request_response_rejected(context):
    payload, wire, kw, verify, issuer, responder, _, _ = context
    result = protocol.process_request(wire, **kw)
    with pytest.raises(ValueError):
        protocol.verify_response(result.replace(b'"position_count":1', b'"position_count":0'), **verify)
    forged = protocol._sign("response", json.loads(result)["payload"],
                            ECC.generate(curve="Ed25519"))
    with pytest.raises(ValueError):
        protocol.verify_response(forged, **verify)
    with pytest.raises(ValueError):
        protocol.verify_response(result, **{**verify, "now": NOW + 60})
    other = protocol.sign_request({**payload, "request_id": "d" * 32},
                                  issuer_key=issuer, audience=AUDIENCE, now=NOW)
    with pytest.raises(ValueError):
        protocol.verify_response(result, **{**verify, "expected_request": other})


def test_failed_observation_never_reports_flat(context):
    _, wire, kw, verify, *_ = context
    def fail(_):
        raise TimeoutError("PRIVATE_REASON")
    reply = protocol.process_request(wire, **{**kw, "fetch": fail})
    snapshot = protocol.verify_response(reply, **verify)
    assert snapshot["assessment"] == "UNKNOWN"
    assert snapshot["position_count"] is None
    assert b"PRIVATE_REASON" not in reply


@pytest.fixture
def durable_context(context, tmp_path):
    pytest.importorskip("fcntl")
    from tools.github_diagnostic_journal import DiagnosticJournal
    root = tmp_path / "journal"
    root.mkdir(mode=0o700)
    journal = DiagnosticJournal(root)
    journal.initialize()
    payload, wire, kw, verify, issuer, responder, claims, reads = context
    kw.pop("reserve")
    return journal, payload, wire, kw, verify, issuer, responder, reads


def test_durable_restart_and_historical_delivery(durable_context):
    from tools.github_diagnostic_journal import DiagnosticJournal, verify_historical_response
    journal, _, wire, kw, verify, _, _, reads = durable_context
    reply = journal.process(wire, **kw)
    restarted = DiagnosticJournal(journal.directory)
    with pytest.raises(ValueError):
        restarted.process(wire, **kw)
    assert len(reads) == 7
    args = {k: v for k, v in verify.items() if k not in {"expected_request", "now"}}
    delayed = NOW + 3600
    attempts = []
    def lost_ack(request, response):
        attempts.append((request, response))
        raise TimeoutError("unknown POST outcome")
    with pytest.raises(TimeoutError):
        restarted.deliver_pending(**args, clock=lambda: delayed, post=lost_ack)
    def acknowledged(request, response):
        attempts.append((request, response))
        return True
    assert restarted.deliver_pending(**args, clock=lambda: delayed, post=acknowledged) == 1
    assert restarted.deliver_pending(**args, clock=lambda: delayed, post=acknowledged) == 0
    assert attempts == [(wire, reply), (wire, reply)]
    with pytest.raises(ValueError):
        protocol.verify_response(reply, **{**verify, "now": delayed})
    historical = verify_historical_response(reply, **{**verify, "now": delayed})
    assert historical["observed_at"] == NOW and historical["fresh"] is False
    assert historical["snapshot"]["position_count"] == 1
    assert len(reads) == 7


def test_interrupted_reservation_is_never_reobserved(durable_context, monkeypatch):
    from tools import github_diagnostic_protocol as p
    from tools.github_diagnostic_journal import DiagnosticJournal
    journal, _, wire, kw, _, _, _, reads = durable_context
    def interrupted(_):
        raise KeyboardInterrupt
    with monkeypatch.context() as patch:
        patch.setattr(p, "observe", interrupted)
        with pytest.raises(KeyboardInterrupt):
            journal.process(wire, **kw)
    with pytest.raises(ValueError):
        DiagnosticJournal(journal.directory).process(wire, **kw)
    assert not reads


def test_missing_or_tampered_journal_fails_closed(durable_context):
    journal, _, wire, kw, _, _, _, reads = durable_context
    journal.path.unlink()
    with pytest.raises(FileNotFoundError):
        journal.process(wire, **kw)
    assert not reads


def test_pruning_preserves_pending_and_blocks_clock_rollback(durable_context):
    from tools.github_diagnostic_journal import RETENTION_SECONDS
    journal, payload, wire, kw, verify, issuer, _, reads = durable_context
    journal.process(wire, **kw)
    args = {k: v for k, v in verify.items() if k not in {"expected_request", "now"}}
    later = NOW + RETENTION_SECONDS + 100
    new = {**payload, "request_id": "c"*32, "issued_at": later, "expires_at": later+60}
    wire_new = protocol.sign_request(new, issuer_key=issuer, audience=AUDIENCE, now=later)
    journal.process(wire_new, **{**kw, "clock": lambda: later})
    assert len(journal._load()["entries"]) == 2  # old unacknowledged receipt stays
    assert journal.deliver_pending(**args, clock=lambda: later, post=lambda *_: True) == 2
    newest = {**new, "request_id": "d"*32}
    journal.process(protocol.sign_request(newest, issuer_key=issuer, audience=AUDIENCE,
                                         now=later), **{**kw, "clock": lambda: later})
    assert "b"*32 not in journal._load()["entries"]
    with pytest.raises(ValueError):
        journal.process(wire, **kw)
    assert len(reads) == 21


def test_bounded_cycle_ignores_unsigned_and_replayed_requests(durable_context):
    journal, payload, wire, kw, _, issuer, _, reads = durable_context
    other = protocol.sign_request({**payload, "request_id": "c"*32},
                                  issuer_key=issuer, audience=AUDIENCE, now=NOW)
    class Transport:
        sent = []
        def requests(self, now):
            return [b"unsigned", wire, wire, other]
        def post(self, request, response):
            self.sent.append((request, response))
            return True
    transport = Transport()
    assert journal.run_once(enabled=False, transport=transport, **kw)["observed"] == 0
    assert journal.run_once(enabled=True, transport=transport, **kw)["observed"] == 1
    assert journal.run_once(enabled=True, transport=transport, **kw)["observed"] == 1
    assert journal.run_once(enabled=True, transport=transport, **kw)["observed"] == 0
    assert len(reads) == 14
    assert [x[0] for x in transport.sent] == [wire, other]


def test_fixed_github_transport_no_redirect_or_dynamic_endpoint(context):
    from tools.github_diagnostic_transport import (
        GitHubDiagnosticTransport, REQUEST_MARKER, RESPONSE_MARKER, ISSUE_URL)
    from tools.github_status_reporter import ISSUE_URL as STATUS_URL
    from tools.github_diagnostic_issuer import ISSUE_URL as ISSUER_URL
    assert ISSUE_URL == ISSUER_URL == "https://api.github.com/repos/svobodaXXI/BybitScanner/issues/1653/comments"
    assert STATUS_URL == "https://api.github.com/repos/svobodaXXI/BybitScanner/issues/1654/comments"
    assert STATUS_URL != ISSUE_URL
    _, wire, kw, _, _, _, _, _ = context
    signed = protocol.process_request(wire, **kw)
    calls = []
    class Reply:
        def __init__(self, code, payload):
            self.status_code = code
            self.payload = payload
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def iter_content(self, chunk_size):
            yield json.dumps(self.payload).encode()
    def request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        if method == "GET":
            return Reply(200, [{"body": "untrusted"}, {"body": REQUEST_MARKER+wire.decode()}])
        return Reply(201, {"id": 1, "body": kwargs["json"]["body"]})
    transport = GitHubDiagnosticTransport(request=request, token="x"*40)
    assert transport.requests(NOW) == [wire]
    assert transport.post(wire, signed) is True
    assert calls[1][2]["json"]["body"] == RESPONSE_MARKER+signed.decode()
    assert all(url == ISSUE_URL and kwargs["allow_redirects"] is False
               for _, url, kwargs in calls)
    transport = GitHubDiagnosticTransport(request=lambda *a, **k: Reply(302, {}), token="x"*40)
    with pytest.raises(ValueError):
        transport.requests(NOW)


def test_trusted_issuer_binds_key_and_fixed_request(context):
    from tools.github_diagnostic_issuer import make_request
    payload, wire, _, _, issuer, responder, *_ = context
    public = {"audience": AUDIENCE,
              "issuer_public": issuer.public_key().export_key(format="raw").hex(),
              "responder_public": responder.public_key().export_key(format="raw").hex()}
    request = {k: payload[k] for k in ("request_id", "issued_at", "expires_at")}
    seed = issuer.seed.hex()
    assert make_request(public, request, seed, NOW) == wire
    with pytest.raises(ValueError):
        make_request(public, {**request, "operation": "start"}, seed, NOW)
    with pytest.raises(ValueError):
        make_request(public, request, responder.seed.hex(), NOW)
    with pytest.raises(ValueError):
        make_request(public, request, seed, request["expires_at"])


def test_runtime_opt_in_and_pinned_release_precede_network(durable_context, tmp_path, monkeypatch):
    import os
    from tools import github_diagnostic_runtime as runtime
    journal, _, _, _, _, issuer, responder, _ = durable_context
    directory = tmp_path / "protected"
    directory.mkdir(mode=0o700)
    path = directory / "config.json"
    config = {"enabled": False, "release_sha": "a"*40, "audience": AUDIENCE,
              "issuer_public": issuer.public_key().export_key(format="raw").hex(),
              "responder_seed": responder.seed.hex()}
    def put():
        path.write_text(json.dumps(config))
        path.chmod(0o600)
    put()
    calls = []
    def pin(*args, **kwargs):
        calls.append("pin")
        raise ValueError("unpinned release")
    def network():
        pytest.fail("unexpected network session")
    monkeypatch.setattr(runtime, "_pin_release", pin)
    args = {"config_dir": directory, "state_dir": journal.directory,
            "session_factory": network, "uid": os.geteuid()}
    assert runtime.run_once(**args)["enabled"] is False
    assert not calls
    config["enabled"] = True
    put()
    with pytest.raises(ValueError, match="unpinned"):
        runtime.run_once(**args)
    assert calls == ["pin"]
    path.chmod(0o644)
    with pytest.raises(ValueError, match="unprotected"):
        runtime.run_once(**args)
    assert calls == ["pin"]
    config["issuer_public"] = responder.public_key().export_key(format="raw").hex()
    put()
    with pytest.raises(ValueError, match="independent"):
        runtime.run_once(**args)
    assert calls == ["pin"]


def test_host_enable_rejects_uninitialized_journal_before_systemd(durable_context, tmp_path, monkeypatch):
    import os
    from tools import github_diagnostic_runtime as runtime
    _, _, _, _, _, issuer, responder, _ = durable_context
    directory = tmp_path / "protected"
    directory.mkdir(mode=0o700)
    path = directory / "config.json"
    path.write_text(json.dumps({"enabled": True, "release_sha": "a"*40,
                               "audience": AUDIENCE,
                               "issuer_public": issuer.public_key().export_key(format="raw").hex(),
                               "responder_seed": responder.seed.hex()}))
    path.chmod(0o600)
    monkeypatch.setattr(runtime, "_pin_release", lambda *a, **k: None)
    monkeypatch.setattr(runtime, "_token", lambda _: "x"*40)
    def systemd(*args, **kwargs):
        pytest.fail("systemd must not be invoked")
    result = runtime.enable_diagnostic("a"*40, config_dir=directory,
                                       state_dir=tmp_path / "missing",
                                       uid=os.geteuid(), run=systemd)
    assert result.startswith("BLOCKED:")


@pytest.mark.parametrize("defect, expected", [
    ("format", "stage=SEED_FORMAT"),
    ("pin", "stage=KEY_PIN"),
    ("expired", "stage=REQUEST_VALIDATION"),
    ("http", "stage=PUBLISH http=403"),
    ("publish", "stage=PUBLISH"),
])
def test_issuer_failure_evidence_is_bounded(context, monkeypatch, capsys, defect, expected):
    from urllib.error import HTTPError
    from tools import github_diagnostic_issuer as module
    payload, _, _, _, issuer, responder, *_ = context
    public = {"audience": AUDIENCE,
              "issuer_public": issuer.public_key().export_key(format="raw").hex(),
              "responder_public": responder.public_key().export_key(format="raw").hex()}
    request = {k: payload[k] for k in ("request_id", "issued_at", "expires_at")}
    seed = issuer.seed.hex()
    if defect == "format":
        seed = "SECRET_WRONG_FORMAT"
    if defect == "pin":
        seed = responder.seed.hex()
    monkeypatch.setenv("GITHUB_REPOSITORY", "svobodaXXI/BybitScanner")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/diagnostic-issuer")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("DIAGNOSTIC_ISSUER_SEED", seed)
    monkeypatch.setenv("DIAGNOSTIC_GITHUB_TOKEN", "SECRET_TOKEN_NOT_FOR_LOGS")
    monkeypatch.setattr(module, "_object", lambda path: public if path == module.PUBLIC else request)
    monkeypatch.setattr(module.time, "time", lambda: NOW if defect != "expired" else request["expires_at"])
    def publish(*args):
        if defect == "http":
            raise HTTPError("https://example.invalid/SECRET", 403, "SECRET_HTTP_BODY", {}, None)
        if defect == "publish":
            raise RuntimeError("SECRET_EXCEPTION")
        pytest.fail("publication must not be attempted")
    monkeypatch.setattr(module, "publish", publish)
    assert module.main() == 2
    out = capsys.readouterr().out
    assert out == "SIGNED_OBSERVATION_REQUEST_BLOCKED " + expected + "\n"
    assert "SECRET" not in out and seed not in out


@pytest.mark.parametrize("token", ["ghs_" + "x" * 36, "ghs_123_" + "x" * 230 + "." + "y" * 230 + "." + "z" * 60])
def test_issuer_accepts_opaque_actions_credentials(monkeypatch, token):
    from tools import github_diagnostic_issuer as module
    calls = []
    class Response:
        status = 201
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def read(self, limit):
            return module.json.dumps({"id": 1, "body": module.REQUEST_MARKER + "signed"}).encode()
    class Opener:
        def open(self, request, timeout):
            assert request.get_header("Authorization") == "Bearer " + token
            assert request.full_url == "https://api.github.com/repos/svobodaXXI/BybitScanner/issues/1653/comments"
            calls.append(True)
            return Response()
    monkeypatch.setattr(module, "build_opener", lambda *args: Opener())
    module.publish(b"signed", token)
    assert calls == [True]


@pytest.mark.parametrize("token", ["", "a b", "a\nb", "a\rb", "a\tb", "a" + chr(127), "a" + chr(233)])
def test_issuer_rejects_invalid_authorization_header(monkeypatch, token):
    from tools import github_diagnostic_issuer as module
    monkeypatch.setattr(module, "build_opener", lambda *_: pytest.fail("network forbidden"))
    with pytest.raises(module.InvalidPublicationCredential):
        module.publish(b"signed", token)


@pytest.mark.parametrize("defect", [None, "disabled", "missing_receipt", "wrong_predecessor",
                                    "changed_unit", "wrong_installed_bytes", "unprotected_pin",
                                    "missing_journal", "deferred", "deferred_missing_phase",
                                    "deferred_wrong_predecessor", "deferred_untrusted",
                                    "deferred_conflicting", "deferred_wrong_target",
                                    "deferred_changed_unit", "deferred_missing_journal",
                                    "deferred_missing_intent", "deferred_unpinned_reader",
                                    "retargeted", "retargeted_missing_intent",
                                    "retargeted_legacy_paused", "retargeted_missing_completed",
                                    "retargeted_legacy_missing_completed", "retargeted_legacy_missing_intent",
                                    "retargeted_legacy_conflicting", "retargeted_corrupt_deferred",
                                    "retargeted_wrong_predecessor", "retargeted_wrong_target",
                                    "retargeted_conflicting", "retargeted_duplicate",
                                    "retargeted_untrusted", "retargeted_missing_units",
                                    "retargeted_prior_confirmed", "retargeted_changed_unit",
                                    "retargeted_missing_journal", "retargeted_unpinned_reader",
                                    "retargeted_same_target_phase"])
def test_release_pin_continues_only_with_exact_owner_transaction(tmp_path, context, defect):
    import os
    from tools import github_diagnostic_runtime as runtime
    from tools.github_diagnostic_journal import DiagnosticJournal
    from tools.vps_release_identity import git_blob_hash

    _, _, _, _, issuer, responder, _, _ = context
    old, target = "c" * 40, "d" * 40
    root, config_dir, state_dir, unit_dir, transactions = (
        tmp_path / name for name in ("release", "config", "state", "units", "transactions"))
    for directory in (root, config_dir, state_dir, unit_dir, transactions):
        directory.mkdir(mode=0o700)
    DiagnosticJournal(state_dir).initialize()
    journal = DiagnosticJournal(state_dir)
    before_journal = journal.path.read_bytes()
    config = {"enabled": defect != "disabled", "release_sha": old, "audience": AUDIENCE,
              "issuer_public": issuer.public_key().export_key(format="raw").hex(),
              "responder_seed": responder.seed.hex()}
    config_path = config_dir / "config.json"
    config_path.write_text(json.dumps(config))
    config_path.chmod(0o600)
    before_config = config_path.read_bytes()
    blobs = {}
    for name in (*runtime.PINNED, "terminal/runtime/paper_http_server.py",
                 "tools/paper_maintenance.py"):
        file = root / name
        file.parent.mkdir(parents=True, exist_ok=True)
        data = name.encode("ascii")
        file.write_bytes(data)
        file.chmod(0o644)
        blobs[name] = git_blob_hash(data)
    for name in runtime.NAMES:
        unit = unit_dir / name
        unit.write_bytes((root / "deploy/systemd" / name).read_bytes())
        unit.chmod(0o644)
    target_manifest = {"build_sha": target, "blobs": blobs}
    previous = {"build_sha": old, "blobs": dict(blobs)}
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(target_manifest))
    manifest_path.chmod(0o600)
    transaction = transactions / target
    transaction.mkdir(mode=0o700)
    (transactions / ".release.lock").touch(mode=0o600)
    if defect == "wrong_predecessor":
        previous["build_sha"] = "e" * 40
    if defect in ("changed_unit", "deferred_changed_unit", "retargeted_changed_unit"):
        previous["blobs"]["deploy/systemd/" + runtime.NAMES[0]] = "f" * 40
    for name, data in (("old.json", previous), ("target.json", target_manifest)):
        file = transaction / name
        file.write_text(json.dumps(data))
        file.chmod(0o600)
    intent = transactions / (".stop-invoked-" + target)
    intent.write_bytes(b"STOP_INVOKED; not install authorization\\n")
    intent.chmod(0o600)
    exceptional = bool(defect and defect.startswith("deferred"))
    retargeted = bool(defect and defect.startswith("retargeted"))
    if defect != "missing_receipt" and not retargeted and (not exceptional or defect == "deferred_conflicting"):
        receipt = transactions / (".stop-confirmed-" + target)
        receipt.write_bytes(f"CANONICAL_ALL_STOP_CONFIRMED:{old}:{target}\n".encode("ascii"))
        receipt.chmod(0o600)
    if exceptional:
        for phase in ("deferred", "continuation-invoked", "completed"):
            if defect == "deferred_missing_phase" and phase == "continuation-invoked":
                continue
            path = transactions / (".known-natural-drain-" + phase + "-" + target)
            predecessor = "e" * 40 if defect == "deferred_wrong_predecessor" else old
            successor = "f" * 40 if defect == "deferred_wrong_target" else target
            path.write_bytes(f"KNOWN_NATURAL_DRAIN:{phase}:{predecessor}:{successor}\n".encode("ascii"))
            path.chmod(0o666 if defect == "deferred_untrusted" and phase == "completed" else 0o600)
        if defect == "deferred_missing_intent":
            intent.unlink()
        if defect == "deferred_unpinned_reader":
            (root / "tools/paper_maintenance.py").chmod(0o664)
    if retargeted:
        prior = "b" * 40
        intent.unlink()
        for candidate in (prior, "a" * 40) if defect == "retargeted_duplicate" else (prior,):
            prior_intent = transactions / (".stop-invoked-" + candidate)
            if defect not in ("retargeted_missing_intent", "retargeted_legacy_missing_intent"):
                prior_intent.write_bytes(b"STOP_INVOKED; not install authorization\\n")
                prior_intent.chmod(0o600)
            if not defect.startswith("retargeted_legacy"):
                deferred = transactions / (".known-natural-drain-deferred-" + candidate)
                predecessor = "e" * 40 if defect == "retargeted_corrupt_deferred" else old
                deferred.write_bytes(f"KNOWN_NATURAL_DRAIN:deferred:{predecessor}:{candidate}\n".encode("ascii"))
                deferred.chmod(0o600)
            for phase in ("invoked", "completed"):
                if defect in ("retargeted_missing_completed", "retargeted_legacy_missing_completed") and phase == "completed":
                    continue
                predecessor = "e" * 40 if defect == "retargeted_wrong_predecessor" else old
                successor = "f" * 40 if defect == "retargeted_wrong_target" else target
                receipt = transactions / (".unsealed-paused-" + phase + "-" + candidate)
                receipt.write_bytes(
                    f"UNSEALED_PAUSED_CONTINUATION:{predecessor}:{candidate}:{successor}\n".encode("ascii")
                )
                receipt.chmod(0o666 if defect == "retargeted_untrusted" else 0o600)
        if defect != "retargeted_missing_units":
            (transaction / "units.json").write_text("{}")
            (transaction / "units.json").chmod(0o600)
        if defect in ("retargeted_conflicting", "retargeted_legacy_conflicting"):
            intent.write_bytes(b"STOP_INVOKED; not install authorization\\n")
            intent.chmod(0o600)
        if defect == "retargeted_prior_confirmed":
            receipt = transactions / (".stop-confirmed-" + prior)
            receipt.write_bytes(f"CANONICAL_ALL_STOP_CONFIRMED:{old}:{prior}\n".encode("ascii"))
            receipt.chmod(0o600)
        if defect == "retargeted_same_target_phase":
            receipt = transactions / (".known-natural-drain-continuation-invoked-" + prior)
            receipt.write_bytes(f"KNOWN_NATURAL_DRAIN:continuation-invoked:{old}:{prior}\n".encode("ascii"))
            receipt.chmod(0o600)
        if defect == "retargeted_unpinned_reader":
            (root / "tools/paper_maintenance.py").chmod(0o664)
    if defect == "wrong_installed_bytes":
        (root / "terminal/runtime/paper_http_server.py").write_bytes(b"changed")
    if defect == "unprotected_pin":
        (root / runtime.PINNED[0]).chmod(0o664)
    if defect in ("missing_journal", "deferred_missing_journal", "retargeted_missing_journal"):
        journal.path.unlink()
    kw = dict(root=root, manifest_path=manifest_path, transactions=transactions,
              config_dir=config_dir, state_dir=state_dir, unit_dir=unit_dir, uid=os.geteuid())
    if defect in (None, "deferred", "retargeted", "retargeted_legacy_paused"):
        assert runtime.carry_forward_pin(**kw) == "ADVANCED"
        assert json.loads(config_path.read_bytes()) == {**config, "release_sha": target}
        assert config_path.stat().st_mode & 0o777 == 0o600
        assert runtime.carry_forward_pin(**kw) == "UNCHANGED"
    elif defect == "disabled":
        assert runtime.carry_forward_pin(**kw) == "SKIPPED_DISABLED"
        assert config_path.read_bytes() == before_config
    else:
        with pytest.raises((ValueError, OSError)):
            runtime.carry_forward_pin(**kw)
        assert config_path.read_bytes() == before_config
    if defect in ("missing_journal", "deferred_missing_journal", "retargeted_missing_journal"):
        assert not journal.path.exists()
    else:
        assert journal.path.read_bytes() == before_journal


@pytest.mark.parametrize("case,expected", [
    ("absent", "UNCONFIGURED"), ("disabled", "DISABLED"),
    ("stale", "MISMATCH"), ("matched", "MATCHED"),
    ("bad_source", "UNPROVEN"), ("bad_config", "UNPROVEN"),
    ("wrong_manifest", "UNPROVEN"), ("symlink", "UNPROVEN"),
])
def test_read_pin_status_is_read_only(tmp_path, context, case, expected):
    import os
    from tools import github_diagnostic_runtime as runtime
    from tools.vps_release_identity import git_blob_hash

    _, _, _, _, issuer, responder, _, _ = context
    target = "d" * 40
    root, config_dir = tmp_path / "release", tmp_path / "config"
    root.mkdir(mode=0o700)
    blobs = {}
    for name in (*runtime.PINNED, "terminal/runtime/paper_http_server.py"):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(name.encode("ascii"))
        path.chmod(0o644)
        blobs[name] = git_blob_hash(path.read_bytes())
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"build_sha": "c" * 40 if case == "wrong_manifest" else target,
                                    "blobs": blobs}))
    manifest.chmod(0o600)
    if case != "absent":
        config_dir.mkdir(mode=0o700)
        config = {"enabled": case != "disabled",
                  "release_sha": "c" * 40 if case == "stale" else target,
                  "audience": AUDIENCE,
                  "issuer_public": issuer.public_key().export_key(format="raw").hex(),
                  "responder_seed": responder.seed.hex()}
        path = config_dir / "config.json"
        path.write_text(json.dumps(config))
        path.chmod(0o644 if case == "bad_config" else 0o600)
        if case == "symlink":
            path.rename(config_dir / "other.json")
            path.symlink_to(config_dir / "other.json")
    if case == "bad_source":
        (root / runtime.PINNED[0]).write_bytes(b"changed")
    before = {str(p): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert runtime.read_pin_status(
        target, root=root, manifest_path=manifest, config_dir=config_dir,
        uid=os.geteuid(),
    ) == expected
    assert {str(p): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize("action,postcheck", [
    ("update", "VERIFIED_EDITOR_ONLY"),
    ("start", "VERIFIED_PAPER_READY"),
    ("update-and-start", "VERIFIED_PAPER_READY"),
    ("update-and-start", "VERIFIED_PAPER_CORE_ONLY"),
    ("start", "BLOCKED"),
    ("start", "NOT_APPLICABLE"),  # legacy journal receipt, not readiness
])
def test_signed_owner_outcome_reuses_durable_reservation_and_correlation(
    context, tmp_path, action, postcheck,
):
    from tools.github_diagnostic_journal import DiagnosticJournal, verify_historical_response
    from tools.github_diagnostic_issuer import make_request
    payload, _, _, _, issuer, responder, _, reads = context
    identity = {"owner_request_id": "c" * 32, "owner_action": action, "target_sha": "d" * 40}
    public = {"audience": AUDIENCE,
              "issuer_public": issuer.public_key().export_key(format="raw").hex(),
              "responder_public": responder.public_key().export_key(format="raw").hex()}
    request = {**{k: payload[k] for k in ("request_id", "issued_at", "expires_at")}, **identity}
    wire = make_request(public, request, issuer.seed.hex(), NOW)
    assert json.loads(wire)["payload"]["operation"] == "owner_status"
    directory = tmp_path / "state"
    directory.mkdir(mode=0o700)
    journal = DiagnosticJournal(directory)
    journal.initialize()
    expected = dict(identity, state="FINISHED_OK", result="success", exit_code=0,
                    postcheck=postcheck)
    calls = []
    def reader(rid, action, sha):
        calls.append((rid, action, sha))
        return expected
    args = dict(issuer_public=issuer.public_key(), responder_key=responder,
                audience=AUDIENCE, clock=lambda: NOW,
                fetch=lambda _: pytest.fail("unexpected observer API read"), owner_status=reader)
    reply = journal.process(wire, **args)
    assert calls == [tuple(identity.values())]
    kwargs = dict(expected_request=wire, issuer_public=issuer.public_key(),
                  responder_public=responder.public_key(), audience=AUDIENCE, now=NOW)
    assert protocol.verify_response(reply, **kwargs) == expected
    assert verify_historical_response(reply, **{**kwargs, "now": NOW + 400})["snapshot"] == expected
    with pytest.raises(ValueError):
        journal.process(wire, **args)
    assert len(calls) == 1
    forged = json.loads(reply)["payload"]
    for change in ({"owner_request_id": "e"*32}, {"target_sha": "f"*40},
                   {"owner_action": "stop"}, {"postcheck": "UNKNOWN"}, {"exit_code": 2},
                   {"origin": "private-desktop"}, {"state": "RUNNING"}):
        response = protocol._sign("response", {**forged, "snapshot": {**expected, **change}}, responder)
        with pytest.raises(ValueError):
            protocol.verify_response(response, **kwargs)
    delivered = []
    assert journal.deliver_pending(issuer_public=issuer.public_key(),
        responder_public=responder.public_key(), audience=AUDIENCE, clock=lambda: NOW,
        post=lambda q, r: delivered.append((q, r)) or True) == 1
    assert delivered == [(wire, reply)]
    assert not reads


@pytest.mark.parametrize("change", [
    {"operation": "start"}, {"operation": "owner_status"},
    {"owner_request_id": "../etc/passwd"}, {"owner_action": "shell"},
    {"target_sha": "a"*12}, {"command": "systemctl start"}, {"owner_action": ["update"]},
])
def test_owner_status_rejects_invalid_request_before_reservation(context, change):
    payload, _, kw, _, issuer, _, claims, reads = context
    valid = dict(payload, operation="owner_status", owner_request_id="c"*32,
                 owner_action="update", target_sha="d"*40)
    if change == {"operation": "owner_status"}:
        valid.pop("target_sha")
    wire = protocol._sign("request", {**valid, **change}, issuer)
    with pytest.raises(ValueError):
        protocol.process_request(wire, **kw,
                                 owner_status=lambda *_: pytest.fail("invalid request read"))
    assert not claims and not reads


@pytest.mark.parametrize("action,state,postcheck", [
    ("update", "FINISHED_OK", "VERIFIED_PAPER_READY"),
    ("stop", "FINISHED_OK", "VERIFIED_PAPER_READY"),
    ("start", "FINISHED_OK", "VERIFIED_EDITOR_ONLY"),
    ("start", "RUNNING", "VERIFIED_PAPER_READY"),
    ("update-and-start", "FAILED", "VERIFIED_PAPER_READY"),
    ("update", "FINISHED_OK", "VERIFIED_PAPER_CORE_ONLY"),
    ("stop", "FINISHED_OK", "VERIFIED_PAPER_CORE_ONLY"),
    ("update-and-start", "RUNNING", "VERIFIED_PAPER_CORE_ONLY"),
    ("update-and-start", "FAILED", "VERIFIED_PAPER_CORE_ONLY"),
])
def test_signed_start_postcheck_cannot_escape_action_and_lifecycle(action, state, postcheck):
    identity = dict(owner_request_id="c" * 32, owner_action=action, target_sha="d" * 40)
    result = "exit-code" if state == "FAILED" else "success"
    code = None if state == "RUNNING" else 2 if state == "FAILED" else 0
    raw = dict(identity, state=state, result=result, exit_code=code, postcheck=postcheck)
    with pytest.raises(ValueError, match="owner postcheck inconsistent"):
        protocol._safe_owner_snapshot(raw, identity)


def test_owner_blocker_roundtrip(context):
    payload, _, kw, _, issuer, responder, _, _ = context
    identity = dict(owner_request_id="c" * 32, owner_action="update-and-start",
                    target_sha="d" * 40)
    request = dict(payload, operation="owner_status", **identity)
    wire = protocol.sign_request(request, issuer_key=issuer, audience=AUDIENCE, now=NOW)
    old = dict(identity, state="FAILED", result="exit-code", exit_code=2,
               postcheck="NOT_RUN")
    expected = dict(old, blocker_code="NATURAL_DRAIN_INCOMPLETE")
    reply = protocol.process_request(wire, **kw, owner_status=lambda *_: expected)
    assert protocol.verify_response(
        reply, expected_request=wire, issuer_public=issuer.public_key(),
        responder_public=responder.public_key(), audience=AUDIENCE, now=NOW
    ) == expected
    assert protocol._safe_owner_snapshot(old, request) == old
    for changes in (dict(blocker_code="UNKNOWN"), dict(blocker_code=None),
                    dict(exit_code=1), dict(state="RUNNING", exit_code=None)):
        with pytest.raises(ValueError):
            protocol._safe_owner_snapshot(dict(expected, **changes), request)


def _activity_fixture():
    counts = dict.fromkeys(protocol._ACTIVITY_COUNTS, 0)
    counts.update(paper_auto_allow=15, paper_auto_wait=13, wait_reentry=11,
                  last_attempt_trade_unproven=8, wait_symbol_owned=2,
                  approved_candidates=24, working_entry_limits=1, entries=2,
                  open_positions=1)
    return dict(counts, state="OBSERVED", build_sha="d" * 40,
                since_ms=NOW * 1000 - protocol.ACTIVITY_WINDOW_MS,
                until_ms=NOW * 1000, sample_count=30, truncated=False)


def test_paper_activity_signed_roundtrip_and_replay(context):
    payload, _, kw, _, issuer, responder, _, reads = context
    request = dict(payload, operation="paper_activity")
    wire = protocol.sign_request(request, issuer_key=issuer, audience=AUDIENCE, now=NOW)
    calls = []
    def read():
        calls.append(True)
        return _activity_fixture()
    reply = protocol.process_request(wire, **kw, paper_activity=read)
    assert protocol.verify_response(
        reply, expected_request=wire, issuer_public=issuer.public_key(),
        responder_public=responder.public_key(), audience=AUDIENCE, now=NOW
    ) == _activity_fixture()
    with pytest.raises(ValueError):
        protocol.process_request(wire, **kw, paper_activity=read)
    assert calls == [True] and reads == []


@pytest.mark.parametrize("changes", [
    {"symbol": "PRIVATEUSDT"}, {"pnl": 100}, {"entry_price": 123},
    {"sample_count": 1}, {"truncated": True}, {"paper_auto_wait": True},
    {"wait_reentry": 999}, {"last_attempt_trade_unproven": 999},
    {"until_ms": NOW * 1000 + 1000, "since_ms": NOW * 1000 + 1000 - protocol.ACTIVITY_WINDOW_MS},
    {"state": "UNKNOWN"},
])
def test_paper_activity_refuses_unapproved_or_inconsistent_public_fields(context, changes):
    payload, _, kw, _, issuer, *_ = context
    wire = protocol.sign_request(dict(payload, operation="paper_activity"),
                                 issuer_key=issuer, audience=AUDIENCE, now=NOW)
    with pytest.raises(ValueError):
        protocol.process_request(wire, **kw, paper_activity=lambda: dict(_activity_fixture(), **changes))


def test_paper_activity_unknown_is_not_zero(context):
    payload, _, kw, _, issuer, responder, *_ = context
    wire = protocol.sign_request(dict(payload, operation="paper_activity"),
                                 issuer_key=issuer, audience=AUDIENCE, now=NOW)
    reply = protocol.process_request(wire, **kw, paper_activity=lambda: {"state": "UNKNOWN"})
    assert protocol.verify_response(
        reply, expected_request=wire, issuer_public=issuer.public_key(),
        responder_public=responder.public_key(), audience=AUDIENCE, now=NOW
    ) == {"state": "UNKNOWN"}


def test_paper_activity_request_cannot_choose_window_or_account(context):
    payload, _, kw, _, issuer, *_ = context
    calls = []
    for extra in ({"since_ms": 1}, {"account": "main"}, {"sql": "SELECT 1"}):
        wire = protocol._sign("request", dict(payload, operation="paper_activity", **extra), issuer)
        with pytest.raises(ValueError):
            protocol.process_request(wire, **kw, paper_activity=lambda: calls.append(True))
    assert calls == []


def test_paper_activity_issuer_only_accepts_named_fixed_operation(context):
    from tools.github_diagnostic_issuer import make_request
    _, _, _, _, issuer, responder, *_ = context
    public = dict(audience=AUDIENCE,
                  issuer_public=issuer.public_key().export_key(format="raw").hex(),
                  responder_public=responder.public_key().export_key(format="raw").hex())
    request = dict(request_id="f" * 32, issued_at=NOW - 1, expires_at=NOW + 60,
                   operation="paper_activity")
    seed = issuer.seed.hex()
    wire = make_request(public, request, seed, NOW)
    assert protocol._verify("request", wire, issuer.public_key())["operation"] == "paper_activity"
    for extra in ({"operation": "start"}, {"account": "main"}):
        with pytest.raises(ValueError):
            make_request(public, dict(request, **extra), seed, NOW)


def test_paper_activity_collector_uses_bounded_snapshot_without_raw_public_data():
    from contextlib import nullcontext
    from types import SimpleNamespace
    from tools.github_diagnostic_runtime import _paper_activity_snapshot
    class Store:
        def read_snapshot(self):
            return nullcontext()
        def get_robot_runtime_state(self, account):
            assert account.value == "paper"
            return object()
        get_robot_autopilot_state = get_robot_runtime_state
        def summarize_recent_robot_auto_decisions(self, account, **kwargs):
            assert account.value == "paper"
            assert kwargs == dict(since_ms=NOW * 1000 - protocol.ACTIVITY_WINDOW_MS,
                                  until_ms=NOW * 1000, limit=2000, include_reentry_breakdown=True)
            return dict(sample_count=32, truncated=False, counts=[
                dict(mode="PAPER_AUTO", outcome="ALLOW", reason_code="ELIGIBLE", count=15),
                dict(mode="PAPER_AUTO", outcome="WAIT", reason_code="REENTRY_THESIS_UNPROVEN", count=11),
                dict(mode="PAPER_AUTO", outcome="WAIT", reason_code="SYMBOL_OWNED", count=2),
                dict(mode="SHADOW", outcome="ALLOW", reason_code="ELIGIBLE", count=4),
            ], reentry_breakdown=[dict(pattern="PRIVATE", blocker="LAST_ATTEMPT_TRADE_UNPROVEN", count=8)])
        def load_active_robot_candidate_states(self, account):
            return (SimpleNamespace(status="APPROVED", symbol="PRIVATEUSDT"),)
        def load_active_robot_entry_orders(self, account):
            return {"PRIVATE_ORDER": object()}
        def load_robot_trades_with_events_since(self, account, since):
            return tuple(SimpleNamespace(entry_time_ms=x) for x in
                         (since-1, since, NOW * 1000 - 1, NOW * 1000))
        def load_open_position_projections(self, account):
            return (object(),)
    raw = _paper_activity_snapshot(Store(), NOW * 1000, "d" * 40)
    expected = dict(_activity_fixture(), sample_count=32, approved_candidates=1)
    assert raw == expected
    assert "PRIVATE" not in json.dumps(raw)


def test_paper_activity_reader_missing_db_does_not_create_it(tmp_path, monkeypatch):
    from tools import github_diagnostic_runtime as runtime
    monkeypatch.setattr(runtime, "verify_release", lambda *a, **k: "d" * 40)
    env_file = tmp_path / "paper.env"
    missing = tmp_path / "absent.sqlite3"
    env_file.write_text("BYBITSCANNER_PAPER_DB=" + str(missing) + "\n")
    result = runtime._read_paper_activity(
        root=tmp_path, manifest_path=tmp_path / "manifest", expected_sha="d" * 40,
        fetch=lambda _: pytest.fail("missing DB must not reach health"), clock=lambda: NOW,
        uid=0, env_file=env_file,
    )
    assert result == {"state": "UNKNOWN"} and not missing.exists()


def test_paper_activity_real_read_only_store_and_identity_fence(tmp_path, monkeypatch):
    from tools import github_diagnostic_runtime as runtime
    from terminal.domain.models import TradingAccountId
    from terminal.persistence.sqlite_store import SQLiteStore
    monkeypatch.setattr(runtime, "verify_release", lambda *a, **k: "d" * 40)
    db = tmp_path / "paper.sqlite3"
    account = TradingAccountId("paper")
    with SQLiteStore.open(db) as store:
        store.initialize_robot_runtime_state(account, updated_at_ms=NOW * 1000)
        store.initialize_robot_autopilot_state(account, updated_at_ms=NOW * 1000)
        identity = store.database_identity
    env_file = tmp_path / "paper.env"
    env_file.write_text("BYBITSCANNER_PAPER_DB=" + str(db) + "\n")
    before = db.read_bytes()
    health = dict(ok=True, component="paper_backend", mode="paper", paper_live_safe=True,
                  build_sha="d" * 40, process_instance_id="host", database_identity=identity)
    args = dict(root=tmp_path, manifest_path=tmp_path / "manifest", expected_sha="d" * 40,
                clock=lambda: NOW, uid=0, env_file=env_file)
    raw = runtime._read_paper_activity(**args, fetch=lambda _: health)
    assert raw["state"] == "OBSERVED" and raw["sample_count"] == 0
    assert all(raw[k] == 0 for k in protocol._ACTIVITY_COUNTS)
    assert raw["native_stages"] == {"state": "UNKNOWN"}
    assert db.read_bytes() == before
    assert runtime._read_paper_activity(
        **args, fetch=lambda _: dict(health, database_identity="wrong")) == {"state": "UNKNOWN"}
    responses = iter((health, dict(health, process_instance_id="new-host")))
    assert runtime._read_paper_activity(
        **args, fetch=lambda _: next(responses)) == {"state": "UNKNOWN"}

    # Only the temporary fixture database changes; the reader remains read-only.
    with SQLiteStore.open(db) as store:
        auto = store.get_robot_autopilot_state(account)
        store.update_robot_autopilot_state(account, mode="PAPER_AUTO",
                                           expected_version=auto.version,
                                           updated_at_ms=NOW * 1000)
    before = db.read_bytes()
    fixture = dict(state="OBSERVED", since_ms=NOW * 1000 + 1000,
                   until_ms=NOW * 1000 + 61_000, sample_count=1,
                   counts=dict.fromkeys(protocol.NATIVE_STAGE_COUNTS, 0))
    calls = []

    def read_stages(since, until):
        calls.append((since, until))
        return fixture

    monkeypatch.setattr(runtime, "_read_native_stages", read_stages)
    raw = runtime._read_paper_activity(**dict(args, clock=lambda: NOW + 120),
                                       fetch=lambda _: health)
    assert raw["native_stages"] == fixture
    assert calls == [(NOW * 1000, (NOW + 120) * 1000)]
    assert db.read_bytes() == before


def _native_fixture():
    counts = dict.fromkeys(protocol.NATIVE_STAGE_COUNTS, 0)
    counts.update(selected=5, cursor_ready=4, window_ready=2,
                  boundary_trigger_absent=2, boundary_trigger_crossing_absent=2)
    return dict(state="OBSERVED", since_ms=NOW * 1000 - 120_000,
                until_ms=NOW * 1000 - 1000, sample_count=2, counts=counts)


def test_native_stage_extension_signed_roundtrip(context):
    payload, _, kw, _, issuer, responder, *_ = context
    wire = protocol.sign_request(dict(payload, operation="paper_activity"),
                                 issuer_key=issuer, audience=AUDIENCE, now=NOW)
    expected = dict(_activity_fixture(), native_stages=_native_fixture())
    reply = protocol.process_request(wire, **kw, paper_activity=lambda: expected)
    assert len(reply) <= protocol.MAX_WIRE
    assert protocol.verify_response(
        reply, expected_request=wire, issuer_public=issuer.public_key(),
        responder_public=responder.public_key(), audience=AUDIENCE, now=NOW
    ) == expected


@pytest.mark.parametrize("changes", [
    {"symbol": "PRIVATEUSDT"}, {"sample_count": 0}, {"sample_count": True},
    {"since_ms": NOW * 1000 - protocol.ACTIVITY_WINDOW_MS - 1},
    {"until_ms": NOW * 1000 + 1}, {"counts": {"PRIVATEUSDT": 1}},
    {"state": "UNKNOWN"},
])
def test_native_stage_extension_rejects_unapproved_fields(context, changes):
    payload, _, kw, _, issuer, *_ = context
    wire = protocol.sign_request(dict(payload, operation="paper_activity"),
                                 issuer_key=issuer, audience=AUDIENCE, now=NOW)
    raw = dict(_activity_fixture(), native_stages=dict(_native_fixture(), **changes))
    with pytest.raises(ValueError):
        protocol.process_request(wire, **kw, paper_activity=lambda: raw)


def test_native_stage_journal_discards_boundary_and_private_fields():
    from types import SimpleNamespace
    from tools.github_diagnostic_runtime import _read_native_stages

    def row(stamp, values):
        return json.dumps({"__REALTIME_TIMESTAMP": str(stamp * 1000),
                           "MESSAGE": "Native PAPER entry stages: " + json.dumps(values)})
    start, end = NOW * 1000 - 180_000, NOW * 1000
    invocation = "a" * 32
    output = "\n".join((
        row(start + 121_000, {"selected": 2, "cursor_ready": 2, "window_ready": 2}),
        row(start + 61_000, {"selected": 3, "cursor_ready": 2, "PRIVATE": 7}),
        row(start + 1_000, {"selected": 99}),
    ))
    calls = []

    def run(args, **kw):
        calls.append(args)
        assert kw["check"] is True and kw["timeout"] <= 5
        return SimpleNamespace(stdout=invocation + "\n" if args[0] == "systemctl" else output)

    raw = _read_native_stages(start, end, run=run)
    assert raw["state"] == "OBSERVED" and raw["sample_count"] == 2
    assert raw["since_ms"] == start + 1_000 and raw["until_ms"] == start + 121_000
    assert raw["counts"]["selected"] == 5 and raw["counts"]["cursor_ready"] == 4
    assert raw["counts"]["window_ready"] == 2 and "PRIVATE" not in json.dumps(raw)
    assert [args[0] for args in calls] == ["systemctl", "journalctl", "systemctl"]
    assert "_SYSTEMD_INVOCATION_ID=" + invocation in calls[1]
    assert "--lines=122" in calls[1] and "--reverse" in calls[1]
    assert "--since=@" + str(start // 1000) in calls[1]


@pytest.mark.parametrize("failure", ["invocation", "single", "oversize", "bad_count", "stale"])
def test_native_stage_journal_unproven_is_unknown(failure):
    from types import SimpleNamespace
    from tools.github_diagnostic_runtime import _read_native_stages
    start, end = NOW * 1000 - 180_000, NOW * 1000
    rows = [
        {"__REALTIME_TIMESTAMP": str((start + 1000) * 1000),
         "MESSAGE": 'Native PAPER entry stages: {"selected": 1}'},
        {"__REALTIME_TIMESTAMP": str((start + 61000) * 1000),
         "MESSAGE": 'Native PAPER entry stages: {"selected": 2}'},
    ]
    if failure == "single":
        rows.pop()
    elif failure == "oversize":
        rows *= 61
    elif failure == "bad_count":
        rows[1]["MESSAGE"] = 'Native PAPER entry stages: {"selected": true}'
    elif failure == "stale":
        rows[0]["__REALTIME_TIMESTAMP"] = str((start - 1) * 1000)
    calls = []
    def run(args, **kw):
        calls.append(args)
        if args[0] == "journalctl":
            return SimpleNamespace(stdout="\n".join(json.dumps(row) for row in reversed(rows)))
        return SimpleNamespace(stdout=("b" if failure == "invocation" and len(calls) > 1 else "a") * 32)
    assert _read_native_stages(start, end, run=run) == {"state": "UNKNOWN"}


def test_palantir_signed_aggregate_roundtrip_and_replay(context):
    payload, _, kw, _, issuer, responder, claims, reads = context
    wire = protocol.sign_request(dict(payload, operation="palantir_box_summary"),
                                 issuer_key=issuer, audience=AUDIENCE, now=NOW)
    snapshot = {"state": "OBSERVED", "pattern": "IKIGAI_BOX", "scanned_all_patterns": 4,
                "counts": {"APPROVED": 2, "OPEN": 1},
                "admission": {"scope": "IKIGAI_BOX_ALL_MODES_SAMPLED_PAPER_AUTO_WAIT",
                              "sample_count": 0, "truncated": False,
                              "wait_reasons": {}}}
    reply = protocol.process_request(wire, **kw, palantir_box_summary=lambda: snapshot)
    assert protocol.verify_response(reply, expected_request=wire,
        issuer_public=issuer.public_key(), responder_public=responder.public_key(),
        audience=AUDIENCE, now=NOW) == snapshot
    assert len(claims) == 1 and not reads
    with pytest.raises(ValueError):
        protocol.process_request(wire, **kw, palantir_box_summary=lambda: snapshot)


def test_palantir_rejects_unavailable_reader_and_private_fields(context):
    payload, _, kw, _, issuer, _, _, _ = context
    wire = protocol.sign_request(dict(payload, operation="palantir_box_summary"),
                                 issuer_key=issuer, audience=AUDIENCE, now=NOW)
    with pytest.raises(ValueError, match="unavailable"):
        protocol.process_request(wire, **kw)
    # Separate reservation state for each invalid response attempt.
    for raw in ({"state": "OBSERVED", "pattern": "IKIGAI_BOX", "scanned_all_patterns": 1,
                 "counts": {"APPROVED": 1}, "symbol": "PRIVATEUSDT"},
                {"state": "OBSERVED", "pattern": "IKIGAI_BOX", "scanned_all_patterns": 1,
                 "counts": {"APPROVED": True}},
                {"state": "OBSERVED", "pattern": "IKIGAI_BOX", "scanned_all_patterns": 1,
                 "counts": {"APPROVED": 2}}):
        local = dict(kw, reserve=lambda rid, digest: True)
        with pytest.raises(ValueError):
            protocol.process_request(wire, **local, palantir_box_summary=lambda: raw)


def test_palantir_signed_wait_reasons_and_rejects_raw_decisions(context):
    payload, _, kw, _, issuer, responder, _, _ = context
    wire = protocol.sign_request(dict(payload, operation="palantir_box_summary"),
                                 issuer_key=issuer, audience=AUDIENCE, now=NOW)
    snapshot = {"state": "OBSERVED", "pattern": "IKIGAI_BOX", "scanned_all_patterns": 2,
                "counts": {"APPROVED": 1},
                "admission": {"scope": "IKIGAI_BOX_ALL_MODES_SAMPLED_PAPER_AUTO_WAIT",
                              "sample_count": 3, "truncated": True,
                              "wait_reasons": {"SYMBOL_OWNED": 2}}}
    reply = protocol.process_request(
        wire, **kw, palantir_box_summary=lambda: snapshot)
    assert protocol.verify_response(
        reply, expected_request=wire, issuer_public=issuer.public_key(),
        responder_public=responder.public_key(), audience=AUDIENCE, now=NOW) == snapshot
    missing = dict(snapshot)
    missing.pop("admission")
    with pytest.raises(ValueError):
        protocol.process_request(
            wire, **dict(kw, reserve=lambda rid, digest: True),
            palantir_box_summary=lambda: missing)
    for change in (
        {"scanned_all_patterns": True},
        {"scanned_all_patterns": 0},
        {"scanned_all_patterns": 2001},
        {"scanned": 2},
        {"admission": {"scope": "IKIGAI_BOX_ALL_MODES_SAMPLED_PAPER_AUTO_WAIT",
                       "sample_count": True, "truncated": False, "wait_reasons": {}}},
        {"admission": {"scope": "IKIGAI_BOX_ALL_MODES_SAMPLED_PAPER_AUTO_WAIT",
                       "sample_count": 3, "truncated": "false", "wait_reasons": {}}},
    ):
        invalid = dict(snapshot, **change)
        with pytest.raises(ValueError):
            protocol.process_request(
                wire, **dict(kw, reserve=lambda rid, digest: True),
                palantir_box_summary=lambda: invalid)
    for extra in ({"raw_decisions": []},
                  {"wait_reasons": {"PRIVATE_REASON": 1}},
                  {"wait_reasons": {"SYMBOL_OWNED": True}},
                  {"wait_reasons": {"SYMBOL_OWNED": 4}}):
        invalid = dict(snapshot, admission=dict(snapshot["admission"], **extra))
        with pytest.raises(ValueError):
            protocol.process_request(
                wire, **dict(kw, reserve=lambda rid, digest: True),
                palantir_box_summary=lambda: invalid)


@pytest.mark.parametrize("state", ["MATCHED", "MISMATCH", "DISABLED", "UNCONFIGURED", "UNPROVEN"])
def test_palantir_pin_status_signed_roundtrip_and_replay(context, state):
    payload, _, kw, _, issuer, responder, _, _ = context
    request = protocol.sign_request(
        dict(payload, operation="palantir_pin_status"),
        issuer_key=issuer, audience=AUDIENCE, now=NOW)
    reads = []
    reply = protocol.process_request(
        request, **dict(kw, fetch=lambda url: reads.append(url)),
        palantir_pin_status=lambda: {"state": state})
    assert protocol.verify_response(
        reply, expected_request=request, issuer_public=issuer.public_key(),
        responder_public=responder.public_key(), audience=AUDIENCE, now=NOW) == {"state": state}
    assert not reads
    with pytest.raises(ValueError):
        protocol.process_request(request, **kw, palantir_pin_status=lambda: {"state": state})


@pytest.mark.parametrize("invalid", [
    {"state": "MATCHED", "release_sha": "private"},
    {"state": "MATCHED", "config": {}},
    {"state": "READY"},
    {"state": None},
    {"state": True},
    {},
])
def test_palantir_pin_status_rejects_unsafe_fields(context, invalid):
    payload, _, kw, _, issuer, _, _, _ = context
    request = protocol.sign_request(
        dict(payload, operation="palantir_pin_status"),
        issuer_key=issuer, audience=AUDIENCE, now=NOW)
    with pytest.raises(ValueError):
        protocol.process_request(request, **kw, palantir_pin_status=lambda: invalid)


def test_palantir_pin_status_requires_reader(context):
    payload, _, kw, _, issuer, _, _, _ = context
    request = protocol.sign_request(
        dict(payload, operation="palantir_pin_status"),
        issuer_key=issuer, audience=AUDIENCE, now=NOW)
    with pytest.raises(ValueError, match="reader unavailable"):
        protocol.process_request(request, **kw)
