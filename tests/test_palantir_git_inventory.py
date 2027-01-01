import pytest
from Crypto.PublicKey import ECC
from tools import github_diagnostic_protocol as protocol
from tools import palantir_hpke_envelope as hpke
from tools.github_diagnostic_issuer import make_request

NOW = 1800000000
OP = "palantir_sync_inventory"
SUMMARY = {"state": "OBSERVED", "head": "1"*40, "stable": "2"*40,
           "tracked_dirty": 0, "untracked": 3, "worktrees": 2,
           "stashes": 1, "truncated": True}


@pytest.fixture
def participants():
    issuer = ECC.generate(curve="Ed25519")
    responder = ECC.generate(curve="Ed25519")
    recipient = ECC.generate(curve="Curve25519")
    public = {"audience": "a"*32,
              "issuer_public": issuer.public_key().export_key(format="raw").hex(),
              "responder_public": responder.public_key().export_key(format="raw").hex()}
    request = {"request_id": "b"*32, "issued_at": NOW, "expires_at": NOW+60,
               "operation": OP, "recipient": recipient.public_key().export_key(format="raw").hex()}
    return issuer, responder, recipient, public, request


def test_sealed_roundtrip(participants):
    issuer, responder, recipient, public, request = participants
    wire = make_request(public, request, issuer.seed.hex(), NOW)
    payload = protocol._verify("request", wire, issuer.public_key())
    reply = hpke.seal_response(snapshot=SUMMARY, request=payload, request_wire=wire,
                               responder_key=responder, recipient_public=recipient.public_key(),
                               audience=public["audience"], observed_at=NOW)
    assert b"tracked_dirty" not in reply
    assert hpke.open_response(reply, issuer_public=issuer.public_key(),
                              responder_public=responder.public_key(), recipient_key=recipient,
                              audience=public["audience"], expected_request_wire=wire,
                              now=NOW)["snapshot"] == SUMMARY


def test_requires_recipient_and_pc_audience(participants):
    issuer, _, _, public, request = participants
    with pytest.raises(ValueError):
        make_request(public, {k:v for k,v in request.items() if k != "recipient"},
                     issuer.seed.hex(), NOW)
    with pytest.raises(ValueError):
        make_request(dict(public, audience=protocol.VPS_DIAGNOSTIC_AUDIENCE),
                     request, issuer.seed.hex(), NOW)


@pytest.mark.parametrize("change", [{"truncated": False}, {"untracked": -1},
                                    {"worktrees": 0}, {"head": "secret"},
                                    {"command": "git reset"}, {"stashes": True}])
def test_invalid_summary(change):
    with pytest.raises(ValueError):
        protocol._safe_sync_inventory(dict(SUMMARY, **change))


def test_real_git_inventory(tmp_path):
    import subprocess
    from tools.palantir_git_inventory import read_inventory, TRACKING

    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args])

    git("init")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "commit", "--allow-empty", "-m", "initial")
    git("remote", "add", "origin", "https://github.com/svobodaXXI/BybitScanner.git")
    head = git("rev-parse", "HEAD").decode().strip()
    git("update-ref", TRACKING, head)
    (tmp_path / "owner.txt").write_text("preserve")
    before = git("status", "--porcelain=v1", "-z")
    result = read_inventory(tmp_path)
    assert result == {"state": "OBSERVED", "head": head, "stable": head,
                      "tracked_dirty": 0, "untracked": 1, "worktrees": 1,
                      "stashes": 0, "truncated": True}
    assert git("status", "--porcelain=v1", "-z") == before
    assert (tmp_path / "owner.txt").read_text() == "preserve"
    git("remote", "set-url", "origin", "https://example.invalid/foreign")
    assert read_inventory(tmp_path) == {"state": "UNPROVEN"}


def test_journal_inventory_receipt_survives_restart(tmp_path, participants):
    from tools.windows_palantir import WindowsJournal
    issuer, responder, recipient, public, request = participants
    wire = make_request(public, request, issuer.seed.hex(), NOW)
    calls = []
    def reader():
        calls.append(True)
        return SUMMARY
    def forbidden(*args):
        raise AssertionError("runtime API must not be used")
    def journal():
        return WindowsJournal(tmp_path, private=lambda *a, **kw: None)
    first = journal()
    first.initialize()
    kwargs = dict(issuer_public=issuer.public_key(), responder_key=responder,
                  audience=public["audience"], clock=lambda: NOW,
                  fetch=forbidden, sync_inventory=reader)
    receipt = first.process(wire, **kwargs)
    assert b"tracked_dirty" not in receipt
    restarted = journal()
    with pytest.raises(ValueError):
        restarted.process(wire, **kwargs)
    assert calls == [True]
    posted = []
    def post(req, response):
        posted.append((req, response))
        return True
    assert restarted.deliver_pending(issuer_public=issuer.public_key(),
                                     responder_public=responder.public_key(),
                                     audience=public["audience"], clock=lambda: NOW,
                                     post=post) == 1
    assert posted == [(wire, receipt)]
    assert hpke.open_response(receipt, issuer_public=issuer.public_key(),
                              responder_public=responder.public_key(), recipient_key=recipient,
                              audience=public["audience"], expected_request_wire=wire,
                              now=NOW)["snapshot"] == SUMMARY
