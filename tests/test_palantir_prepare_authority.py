"""Prepare requests reuse the sealed diagnostic journal but require independent authority."""
import pytest
from Crypto.PublicKey import ECC

from tools import github_diagnostic_protocol as protocol
from tools import github_diagnostic_issuer as issuer_module
from tools import palantir_hpke_envelope as hpke
from tools.windows_palantir import WindowsJournal

NOW = 1_800_000_000
AUDIENCE = "b" * 32
TARGET = "a" * 40
BASELINE = "c" * 40
PREPARED = {"state": "PREPARED", "target": TARGET, "baseline": BASELINE}


@pytest.fixture
def ctx(tmp_path):
    issuer, owner, responder = [ECC.generate(curve="Ed25519") for _ in range(3)]
    recipient = hpke.recipient_key_from_seed(bytes(range(32)).hex())
    payload = dict(version=1, operation=protocol.PREPARE_OPERATION, audience=AUDIENCE,
                   request_id="f" * 32, issued_at=NOW - 1, expires_at=NOW + 60,
                   recipient=recipient.public_key().export_key(format="raw").hex(),
                   target=TARGET, baseline=BASELINE)
    signed = protocol.authorize_prepare(payload, owner_key=owner, audience=AUDIENCE, now=NOW)
    wire = protocol.sign_request(signed, issuer_key=issuer, audience=AUDIENCE, now=NOW)
    journal = WindowsJournal(tmp_path, private=lambda *_: None)
    journal.initialize()
    calls = []

    def executor(target, baseline):
        calls.append((target, baseline))
        return PREPARED

    args = dict(issuer_public=issuer.public_key(), responder_key=responder,
                audience=AUDIENCE, clock=lambda: NOW, fetch=lambda _: pytest.fail("unexpected fetch"),
                prepare_public=owner.public_key(), sync_prepare=executor)
    verify = dict(issuer_public=issuer.public_key(), responder_public=responder.public_key(),
                  recipient_key=recipient, audience=AUDIENCE, expected_request_wire=wire, now=NOW)
    return journal, payload, signed, wire, args, verify, issuer, owner, responder, calls


@pytest.mark.parametrize("defect", [
    "missing_pin", "diagnostic_pin", "responder_pin", "missing_executor",
    "missing_signature", "forged_signature", "target", "baseline", "request_id",
    "recipient", "expires_at", "wrong_audience", "expired",
])
def test_refusal_precedes_durable_reservation(ctx, defect):
    journal, payload, signed, wire, args, _, issuer, _, responder, calls = ctx
    if defect == "missing_pin":
        args.pop("prepare_public")
    elif defect == "diagnostic_pin":
        args["prepare_public"] = issuer.public_key()
        signed = protocol.authorize_prepare(payload, owner_key=issuer,
                                            audience=AUDIENCE, now=NOW)
    elif defect == "responder_pin":
        args["prepare_public"] = responder.public_key()
        signed = protocol.authorize_prepare(payload, owner_key=responder,
                                            audience=AUDIENCE, now=NOW)
    elif defect == "missing_executor":
        args.pop("sync_prepare")
    elif defect == "missing_signature":
        signed.pop(protocol.PREPARE_AUTHORIZATION)
    elif defect == "forged_signature":
        signed[protocol.PREPARE_AUTHORIZATION] = "0" * 128
    elif defect == "target":
        signed["target"] = "d" * 40
    elif defect == "baseline":
        signed["baseline"] = "d" * 40
    elif defect == "request_id":
        signed["request_id"] = "d" * 32
    elif defect == "recipient":
        signed["recipient"] = hpke.recipient_key_from_seed("02" * 32).public_key().export_key(format="raw").hex()
    elif defect == "expires_at":
        signed["expires_at"] += 1
    elif defect == "wrong_audience":
        args["audience"] = "e" * 32
    elif defect == "expired":
        args["clock"] = lambda: NOW + 60

    wire = protocol._sign("request", signed, issuer)
    with pytest.raises(ValueError):
        journal.process(wire, **args)
    assert calls == []
    with journal._lock():
        assert journal._load()["entries"] == {}


def test_preparation_durable_reservation_sealed_receipt_and_no_replay(ctx):
    journal, _, signed, wire, args, verify, _, _, _, calls = ctx
    original = args["sync_prepare"]

    def after_reserve(target, baseline):
        reopened = WindowsJournal(journal.directory, private=lambda *_: None)
        with reopened._lock():
            entry = reopened._load()["entries"][signed["request_id"]]
            assert entry["request"] == wire.hex()
            assert entry["response"] is None
        return original(target, baseline)

    args["sync_prepare"] = after_reserve
    receipt = journal.process(wire, **args)
    assert hpke.open_response(receipt, **verify)["snapshot"] == PREPARED
    assert b"PREPARED" not in receipt
    reopened = WindowsJournal(journal.directory, private=lambda *_: None)
    with pytest.raises(ValueError):
        reopened.process(wire, **args)
    assert calls == [(TARGET, BASELINE)]
    delivered = []
    assert reopened.deliver_pending(
        issuer_public=args["issuer_public"], responder_public=verify["responder_public"],
        audience=AUDIENCE, clock=lambda: NOW,
        post=lambda request, response: delivered.append((request, response)) or True) == 1
    assert delivered == [(wire, receipt)]


@pytest.mark.parametrize("failure", ["interrupted", "incorrect_target", "expired_after_prepare"])
def test_failed_preparation_never_emits_success_or_replays(ctx, failure):
    journal, _, _, wire, args, verify, _, _, _, calls = ctx

    now = [NOW]

    def execute(target, baseline):
        calls.append((target, baseline))
        if failure == "interrupted":
            raise RuntimeError("interrupted")
        if failure == "incorrect_target":
            return {**PREPARED, "target": "f" * 40}
        now[0] = NOW + 60
        return PREPARED

    args["clock"] = lambda: now[0]

    args["sync_prepare"] = execute
    with pytest.raises((ValueError, RuntimeError)):
        journal.process(wire, **args)
    args["clock"] = lambda: NOW
    reopened = WindowsJournal(journal.directory, private=lambda *_: None)
    with pytest.raises(ValueError):
        reopened.process(wire, **args)
    assert calls == [(TARGET, BASELINE)]
    assert reopened.deliver_pending(
        issuer_public=args["issuer_public"], responder_public=verify["responder_public"],
        audience=AUDIENCE, clock=lambda: NOW,
        post=lambda *_: pytest.fail("unexpected publication")) == 0


@pytest.mark.parametrize("operations", [None, {"palantir_sync_inventory"}])
def test_polling_requires_explicit_preparation_allowlist(ctx, operations):
    journal, _, _, wire, args, _, _, _, _, calls = ctx

    class Transport:
        def requests(self, now):
            return [wire]
        def post(self, *_):
            pytest.fail("unexpected publication")

    result = journal.run_once(enabled=True, transport=Transport(), operations=operations, **args)
    assert result == {"enabled": True, "observed": 0, "delivered": 0}
    assert calls == []


def test_separate_pc_route_uses_exact_owner_signed_request(ctx):
    _, payload, signed, wire, _, _, issuer, owner, responder, _ = ctx
    public = dict(audience=protocol.VPS_DIAGNOSTIC_AUDIENCE,
                  issuer_public=issuer.public_key().export_key(format="raw").hex(),
                  responder_public=ECC.generate(curve="Ed25519").public_key().export_key(format="raw").hex())
    pc = dict(public, audience=AUDIENCE,
              responder_public=responder.public_key().export_key(format="raw").hex())
    request = {k: v for k, v in signed.items() if k not in ("version", "audience")}
    assert issuer_module.make_routed_request(
        public, request, issuer.seed.hex(), NOW, pc_public=pc) == wire
    with pytest.raises(ValueError):
        issuer_module.make_routed_request(public, request, issuer.seed.hex(), NOW)
    with pytest.raises(ValueError):
        protocol.authorize_prepare(
            dict(payload, audience=protocol.VPS_DIAGNOSTIC_AUDIENCE), owner_key=owner,
            audience=protocol.VPS_DIAGNOSTIC_AUDIENCE, now=NOW)


def _binding(owner):
    return {"version": 1, "enabled": True,
            "owner_public": owner.public_key().export_key(format="raw").hex(),
            "service_root": "P:\\Palantir", "backing_image": "C:\\Private\\isolated.vhd",
            "volume_guid": "\\\\?\\Volume{11111111-2222-3333-4444-555555555555}\\",
            "max_bytes": 4 * 1024**3}


def test_host_preparation_requires_local_opt_in_and_signed_operation(ctx, monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from pathlib import Path
    from tools import windows_palantir as agent

    journal, _, _, wire, _, verify, issuer, owner, responder, calls = ctx
    binding = _binding(owner)
    values = {"ENABLED": "1", "AUDIENCE": AUDIENCE,
              "ISSUER_PUBLIC": issuer.public_key().export_key(format="raw").hex(),
              "RESPONDER_SEED": responder.seed.hex(), "BUILD_SHA": TARGET,
              "DATABASE_IDENTITY": "d" * 64, "GITHUB_TOKEN": "fixture",
              "PREPARE_ENABLED": "1"}
    settings = {"BYBITSCANNER_PALANTIR_" + name: value for name, value in values.items()}
    service = Path(binding["service_root"])
    owner_root = journal.directory / "owner"
    monkeypatch.setattr(agent, "local_paper_root", lambda _: owner_root)
    monkeypatch.setattr(agent, "volume_identity",
                        lambda path: "service-volume" if path == service else "owner-volume")
    monkeypatch.setattr(agent, "read_inventory",
                        lambda root: {"state": "OBSERVED", "head": BASELINE,
                                      "stable_cached": BASELINE})
    def executor(target, baseline, **kwargs):
        calls.append((target, baseline))
        assert kwargs == dict(service_root=service, expected_guid=binding["volume_guid"],
                              max_bytes=binding["max_bytes"], backing_image=binding["backing_image"])
        return PREPARED
    monkeypatch.setattr(agent, "prepare_revision", executor)
    posted = []
    class Transport:
        def requests(self, now):
            return [wire]
        def post(self, request, response):
            posted.append((request, response))
            return True

    monkeypatch.setattr(agent, "GitHubDiagnosticTransport", lambda **_: Transport())
    kw = dict(directory=journal.directory, settings=settings, clock=lambda: NOW,
              fetch=lambda _: pytest.fail("unexpected PAPER read"),
              journal_factory=lambda _: journal,
              session_factory=lambda: nullcontext(SimpleNamespace(request=None, trust_env=True)))
    assert agent.run_once(**kw)["observed"] == 0
    assert agent.run_once(**kw, prepare_binding=dict(binding, enabled=False))["observed"] == 0
    assert agent.run_once(**kw, prepare_binding=dict(
        binding, owner_public=values["ISSUER_PUBLIC"]))["observed"] == 0
    assert calls == [] and posted == []

    result = agent.run_once(**kw, prepare_binding=binding)
    assert result == {"enabled": True, "observed": 1, "delivered": 1}
    assert calls == [(TARGET, BASELINE)]
    assert len(posted) == 1 and posted[0][0] == wire
    assert hpke.open_response(posted[0][1], **verify)["snapshot"] == PREPARED
    assert agent.run_once(**kw, prepare_binding=binding)["observed"] == 0
    assert calls == [(TARGET, BASELINE)]


@pytest.mark.parametrize("defect", ["owner_volume", "journal_volume", "unknown_baseline", "unproven_inventory"])
def test_prepare_refuses_owner_or_journal_storage_and_unobserved_baseline(ctx, monkeypatch, defect):
    from pathlib import Path
    from tools import windows_palantir as agent

    journal, _, _, _, _, _, _, owner, _, _ = ctx
    binding = _binding(owner)
    service, owner_root = Path(binding["service_root"]), journal.directory / "owner"
    monkeypatch.setattr(agent, "local_paper_root", lambda _: owner_root)
    def volume(path):
        if (path == service or (defect == "owner_volume" and path == owner_root)
                or (defect == "journal_volume" and path == journal.directory)):
            return "service"
        return "other"
    monkeypatch.setattr(agent, "volume_identity", volume)
    snapshot = {"state": "OBSERVED", "head": BASELINE, "stable_cached": BASELINE}
    if defect == "unknown_baseline":
        snapshot.update(head=TARGET, stable_cached=TARGET)
    if defect == "unproven_inventory":
        snapshot = {"state": "UNPROVEN"}
    monkeypatch.setattr(agent, "read_inventory", lambda _: snapshot)
    monkeypatch.setattr(agent, "prepare_revision", lambda *a, **k: pytest.fail("unexpected Git"))
    assert agent.prepare_owner_revision(TARGET, BASELINE, settings={}, directory=journal.directory,
                                        binding=binding) == {"state": "UNPROVEN"}


def test_poll_binding_is_private_optional_and_never_implicitly_enabled(ctx, tmp_path, monkeypatch):
    import json
    from tools import windows_palantir_poller as poller
    _, _, _, _, _, _, _, owner, _, _ = ctx
    root = tmp_path / "poller"
    root.mkdir()
    binding = _binding(owner)
    cfg = root / poller.PREPARE_BINDING_NAME
    private_calls = []
    private = lambda path, directory=False: private_calls.append(path)
    assert poller.load_prepare_binding(root, private=private) is None
    assert not private_calls
    cfg.write_text(json.dumps(binding), encoding="utf-8")
    assert poller.load_prepare_binding(root, private=private) == binding
    assert cfg in private_calls
    def denied(*a, **k):
        raise ValueError("unprotected")
    assert poller.load_prepare_binding(root, private=denied) is None
    from subprocess import TimeoutExpired
    def timed_out(*a, **k):
        raise TimeoutExpired("private ACL check", 10)
    assert poller.load_prepare_binding(root, private=timed_out) is None
    cfg.write_text(json.dumps(dict(binding, enabled=False)), encoding="utf-8")
    assert poller.load_prepare_binding(root, private=private) is None
    cfg.write_text(json.dumps(binding), encoding="utf-8")
    called = []
    poller.poll(root, loader=lambda _: {},
                prepare_loader=lambda path: poller.load_prepare_binding(path, private=private),
                runner=lambda **kwargs: called.append(kwargs) or {"enabled": True})
    assert called[0]["prepare_binding"] == binding


CONTEXT = "1" * 64
APPLIED = {"state": "APPLIED_STOPPED", "target": TARGET, "baseline": BASELINE}


def _application(ctx, *, changes=None, key=None, rid="2" * 32):
    import hashlib
    journal, payload, _, wire, args, verify, issuer, prepare_owner, responder, calls = ctx
    app_owner = ECC.generate(curve="Ed25519") if key is None else key
    body = dict(payload, operation=protocol.APPLY_OPERATION, request_id=rid,
                prepare_request_id=payload["request_id"],
                prepare_digest=hashlib.sha256(wire).hexdigest(),
                owner_context=CONTEXT)
    if changes:
        body.update(changes)
    signed = protocol.authorize_apply(body, owner_key=app_owner, audience=AUDIENCE, now=NOW)
    app_wire = protocol.sign_request(signed, issuer_key=issuer, audience=AUDIENCE, now=NOW)
    applied = []
    def executor(request):
        with journal._lock():
            state = journal._load()
            assert state["apply_block"] == hashlib.sha256(app_wire).hexdigest()
            assert state["entries"][rid]["response"] is None
        applied.append(request)
        return APPLIED
    return app_wire, dict(args, apply_public=app_owner.public_key(), sync_apply=executor,
                          prepare_context=lambda: CONTEXT), applied, app_owner


def _prepare_with_witness(ctx):
    journal, _, _, wire, args, *_ = ctx
    return journal.process(wire, **args, prepare_context=lambda: CONTEXT)


def test_application_witness_and_sealed_receipt_are_durable(ctx):
    journal, payload, _, _, _, verify, *_ = ctx
    prepared_reply = _prepare_with_witness(ctx)
    assert hpke.open_response(prepared_reply, **verify)["snapshot"] == dict(PREPARED, owner_context=CONTEXT)
    app_wire, args, applied, _ = _application(ctx)
    with journal._lock():
        entry = journal._load()["entries"][payload["request_id"]]
        assert entry["prepare_witness"]["context"] == CONTEXT
        assert entry["response"] is not None
    reopened = WindowsJournal(journal.directory, private=lambda *_: None)
    reply = reopened.process(app_wire, **args)
    assert hpke.open_response(reply, **dict(verify, expected_request_wire=app_wire))["snapshot"] == APPLIED
    assert b"APPLIED_STOPPED" not in reply
    assert len(applied) == 1
    with reopened._lock():
        assert "apply_block" not in reopened._load()
    with pytest.raises(ValueError):
        reopened.process(app_wire, **args)
    assert len(applied) == 1


@pytest.mark.parametrize("defect", ["no_prepare", "old_receipt", "failed_prepare", "digest",
                                    "wrong_context", "changed_context", "missing_apply_key",
                                    "prepare_key", "issuer_key", "responder_key", "tampered_target",
                                    "expired_prepare", "recipient"])
def test_application_refusals_before_execution(ctx, defect):
    journal, payload, _, wire, args, verify, issuer, prepare_owner, responder, _ = ctx
    if defect == "old_receipt":
        journal.process(wire, **args)
    elif defect == "failed_prepare":
        journal.process(wire, **dict(args, sync_prepare=lambda *_: {"state": "UNPROVEN"}),
                        prepare_context=lambda: CONTEXT)
    elif defect != "no_prepare":
        _prepare_with_witness(ctx)
    changes = {}
    if defect == "digest":
        changes["prepare_digest"] = "9" * 64
    if defect == "wrong_context":
        changes["owner_context"] = "9" * 64
    if defect == "recipient":
        changes["recipient"] = hpke.recipient_key_from_seed("03" * 32).public_key().export_key(format="raw").hex()
    key = {"prepare_key": prepare_owner, "issuer_key": issuer, "responder_key": responder}.get(defect)
    app_wire, app_args, applied, _ = _application(ctx, changes=changes, key=key)
    if defect == "missing_apply_key":
        app_args.pop("apply_public")
    if defect == "changed_context":
        app_args["prepare_context"] = lambda: "9" * 64
    if defect == "tampered_target":
        tampered = protocol._verify("request", app_wire, issuer.public_key())
        tampered["target"] = "9" * 40
        app_wire = protocol._sign("request", tampered, issuer)
    if defect == "expired_prepare":
        # Fresh application TTL, but the earlier preparation is no longer valid.
        tampered = protocol._verify("request", app_wire, issuer.public_key())
        tampered.pop(protocol.APPLY_AUTHORIZATION)
        owner = ECC.generate(curve="Ed25519")
        tampered.update(issued_at=NOW + 60, expires_at=NOW + 120)
        authorized = protocol.authorize_apply(tampered, owner_key=owner, audience=AUDIENCE, now=NOW+60)
        app_wire = protocol.sign_request(authorized, issuer_key=issuer, audience=AUDIENCE, now=NOW+60)
        app_args.update(clock=lambda: NOW+60, apply_public=owner.public_key())
    with pytest.raises(ValueError):
        journal.process(app_wire, **app_args)
    assert not applied
    with journal._lock():
        assert "apply_block" not in journal._load()


@pytest.mark.parametrize("failure", ["interrupted", "unproven", "bad_receipt"])
def test_uncertain_application_blocks_new_ids_even_after_reopen(ctx, failure):
    journal, _, _, _, _, _, *_ = ctx
    _prepare_with_witness(ctx)
    wire, args, _, owner = _application(ctx)
    def executor(_):
        if failure == "interrupted":
            raise RuntimeError("interruption")
        if failure == "bad_receipt":
            return dict(APPLIED, target="9" * 40)
        return {"state": "UNPROVEN"}
    args["sync_apply"] = executor
    if failure == "unproven":
        journal.process(wire, **args)
    else:
        with pytest.raises((RuntimeError, ValueError)):
            journal.process(wire, **args)
    reopened = WindowsJournal(journal.directory, private=lambda *_: None)
    second, second_args, applied, _ = _application(ctx, key=owner, rid="3" * 32)
    with pytest.raises(ValueError):
        reopened.process(second, **second_args)
    assert not applied
    with reopened._lock():
        assert "apply_block" in reopened._load()


def test_application_issuer_routes_only_to_pc(ctx):
    _, _, _, _, _, _, issuer, _, responder, _ = ctx
    app_wire, _, _, _ = _application(ctx)
    signed = protocol._verify("request", app_wire, issuer.public_key())
    public = dict(audience=protocol.VPS_DIAGNOSTIC_AUDIENCE,
                  issuer_public=issuer.public_key().export_key(format="raw").hex(),
                  responder_public=ECC.generate(curve="Ed25519").public_key().export_key(format="raw").hex())
    pc = dict(public, audience=AUDIENCE,
              responder_public=responder.public_key().export_key(format="raw").hex())
    request = {k: v for k, v in signed.items() if k not in ("version", "audience")}
    assert issuer_module.make_routed_request(public, request, issuer.seed.hex(), NOW, pc_public=pc) == app_wire
    with pytest.raises(ValueError):
        issuer_module.make_routed_request(public, request, issuer.seed.hex(), NOW)


def test_application_private_opt_in_is_independent(ctx, tmp_path):
    import json
    from tools import windows_palantir_poller as poller
    _, _, _, _, _, _, _, _, _, _ = ctx
    root = tmp_path / "application"
    root.mkdir()
    cfg = root / poller.APPLY_BINDING_NAME
    key = ECC.generate(curve="Ed25519")
    binding = dict(version=1, enabled=True, owner_public=key.public_key().export_key(format="raw").hex(),
                   owner_root=r"C:\BybitScanner", min_free_bytes=1024**3)
    assert poller.load_apply_binding(root, private=lambda *_: None) is None
    cfg.write_text(json.dumps(binding))
    assert poller.load_apply_binding(root, private=lambda *_: None) == binding
    def denied(*_):
        raise ValueError("unprotected")
    assert poller.load_apply_binding(root, private=denied) is None
    called = []
    poller.poll(root, loader=lambda _: {}, prepare_loader=lambda _: None,
                apply_loader=lambda _: binding,
                runner=lambda **kwargs: called.append(kwargs) or {"enabled": True})
    assert "apply_binding" not in called[0]


def test_windows_poller_application_route_requires_both_pins(ctx, monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from tools import windows_palantir as agent
    journal, _, _, _, _, _, issuer, prepare_owner, responder, _ = ctx
    _prepare_with_witness(ctx)
    app_wire, _, _, owner = _application(ctx)
    apply_binding = dict(version=1, enabled=True,
                         owner_public=owner.public_key().export_key(format="raw").hex(),
                         owner_root=r"C:\BybitScanner", min_free_bytes=1024**3)
    values = {"ENABLED": "1", "AUDIENCE": AUDIENCE,
              "ISSUER_PUBLIC": issuer.public_key().export_key(format="raw").hex(),
              "RESPONDER_SEED": responder.seed.hex(), "BUILD_SHA": BASELINE,
              "DATABASE_IDENTITY": "d" * 64, "GITHUB_TOKEN": "fixture"}
    settings = {"BYBITSCANNER_PALANTIR_" + name: value for name, value in values.items()}
    class Transport:
        def requests(self, now):
            return [app_wire]
        def post(self, *_):
            return True
    monkeypatch.setattr(agent, "GitHubDiagnosticTransport", lambda **_: Transport())
    monkeypatch.setattr(agent, "preparation_context", lambda *_: CONTEXT)
    calls = []
    monkeypatch.setattr(agent, "apply_owner_revision",
                        lambda request, **kw: calls.append((request, kw)) or APPLIED)
    kw = dict(directory=journal.directory, settings=settings, clock=lambda: NOW,
              fetch=lambda _: pytest.fail("unexpected PAPER read"),
              journal_factory=lambda _: journal,
              session_factory=lambda: nullcontext(SimpleNamespace(request=None, trust_env=True)))
    assert agent.run_once(**kw, apply_binding=apply_binding)["observed"] == 0
    assert agent.run_once(**kw, prepare_binding=_binding(prepare_owner))["observed"] == 0
    assert agent.run_once(**kw, prepare_binding=_binding(prepare_owner),
                          apply_binding=dict(apply_binding, owner_public=_binding(prepare_owner)["owner_public"]))["observed"] == 0
    assert calls == []
    result = agent.run_once(**kw, prepare_binding=_binding(prepare_owner), apply_binding=apply_binding)
    assert result["observed"] == 1
    assert len(calls) == 1
    assert agent.run_once(**kw, prepare_binding=_binding(prepare_owner), apply_binding=apply_binding)["observed"] == 0


def test_proven_no_mutation_requires_new_signed_request_without_uncertainty_latch(ctx):
    journal, _, _, _, _, verify, *_ = ctx
    _prepare_with_witness(ctx)
    first, args, _, owner = _application(ctx)
    args["sync_apply"] = lambda _: {"state": "REFUSED_NO_MUTATION"}
    reply = journal.process(first, **args)
    assert hpke.open_response(reply, **dict(verify, expected_request_wire=first))["snapshot"] == {"state": "REFUSED_NO_MUTATION"}
    with journal._lock():
        assert "apply_block" not in journal._load()
    with pytest.raises(ValueError):
        journal.process(first, **args)
    second, second_args, applied, _ = _application(ctx, key=owner, rid="3" * 32)
    journal.process(second, **second_args)
    assert len(applied) == 1
