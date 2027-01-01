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
