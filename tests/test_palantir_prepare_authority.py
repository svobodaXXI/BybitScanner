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
