import unittest

from Crypto.PublicKey import ECC

from tools import github_diagnostic_journal as journal
from tools import github_diagnostic_protocol as protocol
from tools.github_diagnostic_issuer import make_request
from tools import palantir_hpke_envelope as hpke


AUDIENCE = "a" * 32
NOW = 1_800_000_000
BASE = {"request_id": "b" * 32, "issued_at": NOW, "expires_at": NOW + 60}
SNAPSHOT = {
    "state": "OBSERVED", "pattern": "IKIGAI_BOX",
    "scanned_all_patterns": 2, "counts": {"APPROVED": 1},
    "admission": {"scope": "IKIGAI_BOX_ALL_MODES_SAMPLED_PAPER_AUTO_WAIT",
                  "sample_count": 1, "truncated": False,
                  "wait_reasons": {"SYMBOL_OWNED": 1}}}


def _participants():
    issuer = ECC.generate(curve="Ed25519")
    responder = ECC.generate(curve="Ed25519")
    recipient = ECC.generate(curve="Curve25519")
    public = {"audience": AUDIENCE,
              "issuer_public": issuer.public_key().export_key(format="raw").hex(),
              "responder_public": responder.public_key().export_key(format="raw").hex()}
    return issuer, responder, recipient, public


def _sealed(now=NOW + 1, observed_at=NOW + 2, participants=None):
    issuer, responder, recipient, public = participants or _participants()
    recipient_hex = recipient.public_key().export_key(format="raw").hex()
    wire = make_request(
        public, {**BASE, "operation": "palantir_box_summary",
                 "recipient": recipient_hex}, issuer.seed.hex(), now)
    request = protocol._verify("request", wire, issuer.public_key())
    envelope = hpke.seal_response(
        snapshot=SNAPSHOT, request=request, request_wire=wire,
        responder_key=responder, recipient_public=recipient.public_key(),
        audience=AUDIENCE, observed_at=observed_at)
    return issuer, responder, recipient, public, wire, envelope


class PalantirHpkeEnvelopeTests(unittest.TestCase):
    def test_roundtrip_restores_snapshot_and_hides_plaintext(self):
        issuer, responder, recipient, _public, wire, envelope = _sealed()
        self.assertLessEqual(len(envelope), protocol.MAX_WIRE)
        self.assertNotIn(b"IKIGAI_BOX", envelope)
        opened = hpke.open_response(
            envelope, issuer_public=issuer.public_key(),
            responder_public=responder.public_key(), recipient_key=recipient,
            audience=AUDIENCE, expected_request_wire=wire, now=NOW + 3)
        self.assertEqual(opened, {"observed_at": NOW + 2, "snapshot": SNAPSHOT})

    def test_wire_fits_durable_journal_storage_bound(self):
        _, _, _, _, _, envelope = _sealed()
        self.assertEqual(journal._wire(envelope.hex()), envelope)

    def test_journal_verifies_signed_envelope_without_recipient_key(self):
        issuer, responder, recipient, _public, wire, envelope = _sealed()
        verified = hpke.verify_envelope(
            envelope, issuer_public=issuer.public_key(),
            responder_public=responder.public_key(), audience=AUDIENCE,
            expected_request_wire=wire, now=NOW + 3)
        self.assertEqual(verified, {"operation": "palantir_box_summary",
                                    "observed_at": NOW + 2,
                                    "recipient": recipient.public_key().export_key(format="raw").hex()})

    def test_tampered_ciphertext_enc_or_signature_fails_closed(self):
        issuer, responder, recipient, _public, wire, envelope = _sealed()
        text = envelope.decode("ascii")
        flip = {"ciphertext": text.index('"ciphertext":"') + len('"ciphertext":"'),
                "enc": text.index('"enc":"') + len('"enc":"'),
                "signature": text.index('"signature":"') + len('"signature":"')}
        for field, pos in flip.items():
            with self.subTest(field=field):
                char = text[pos]
                forged = (text[:pos] + ("0" if char != "0" else "1")
                          + text[pos + 1:]).encode("ascii")
                with self.assertRaises(ValueError):
                    hpke.open_response(
                        forged, issuer_public=issuer.public_key(),
                        responder_public=responder.public_key(),
                        recipient_key=recipient, audience=AUDIENCE,
                        expected_request_wire=wire, now=NOW + 3)
                with self.assertRaises(ValueError):
                    hpke.verify_envelope(
                        forged, issuer_public=issuer.public_key(),
                        responder_public=responder.public_key(),
                        audience=AUDIENCE, expected_request_wire=wire, now=NOW + 3)

    def test_wrong_recipient_or_responder_key_fails_closed(self):
        issuer, responder, recipient, _public, wire, envelope = _sealed()
        other_recipient = ECC.generate(curve="Curve25519")
        other_responder = ECC.generate(curve="Ed25519")
        with self.assertRaises(ValueError):
            hpke.open_response(envelope, issuer_public=issuer.public_key(),
                               responder_public=responder.public_key(),
                               recipient_key=other_recipient, audience=AUDIENCE,
                               expected_request_wire=wire, now=NOW + 3)
        with self.assertRaises(ValueError):
            hpke.open_response(envelope, issuer_public=issuer.public_key(),
                               responder_public=other_responder.public_key(),
                               recipient_key=recipient, audience=AUDIENCE,
                               expected_request_wire=wire, now=NOW + 3)

    def test_recipient_key_is_bound_to_signed_request(self):
        issuer, responder, recipient, public, wire, envelope = _sealed()
        other_recipient = ECC.generate(curve="Curve25519")
        other_hex = other_recipient.public_key().export_key(format="raw").hex()
        request = protocol._verify("request", wire, issuer.public_key())
        # seal_response rejects a recipient key different from the authenticated request.
        with self.assertRaises(ValueError):
            hpke.seal_response(snapshot=SNAPSHOT, request=request, request_wire=wire,
                               responder_key=responder,
                               recipient_public=other_recipient.public_key(),
                               audience=AUDIENCE, observed_at=NOW + 2)
        # Validly sealed envelope for the other key, but verified against a
        # request that binds this recipient: signature is genuine, recipient
        # is foreign — both checks must reject.
        other_wire = make_request(
            public, {**BASE, "operation": "palantir_box_summary",
                     "recipient": other_hex}, issuer.seed.hex(), NOW + 1)
        other_request = protocol._verify("request", other_wire, issuer.public_key())
        other = hpke.seal_response(
            snapshot=SNAPSHOT, request=other_request, request_wire=other_wire,
            responder_key=responder, recipient_public=other_recipient.public_key(),
            audience=AUDIENCE, observed_at=NOW + 2)
        self.assertEqual(hpke.open_response(
            other, issuer_public=issuer.public_key(),
            responder_public=responder.public_key(), recipient_key=other_recipient,
            audience=AUDIENCE, expected_request_wire=other_wire, now=NOW + 3),
            {"observed_at": NOW + 2, "snapshot": SNAPSHOT})
        with self.assertRaises(ValueError):
            hpke.open_response(other, issuer_public=issuer.public_key(),
                               responder_public=responder.public_key(),
                               recipient_key=recipient, audience=AUDIENCE,
                               expected_request_wire=wire, now=NOW + 3)
        with self.assertRaises(ValueError):
            hpke.verify_envelope(other, issuer_public=issuer.public_key(),
                                 responder_public=responder.public_key(),
                                 audience=AUDIENCE,
                                 expected_request_wire=wire, now=NOW + 3)
        # A validly sealed envelope must not open for an unbound private key.
        with self.assertRaises(ValueError):
            hpke.open_response(envelope, issuer_public=issuer.public_key(),
                               responder_public=responder.public_key(),
                               recipient_key=other_recipient, audience=AUDIENCE,
                               expected_request_wire=wire, now=NOW + 3)
        # Tampering the signed recipient field breaks the signature.
        text = envelope.decode("ascii")
        recipient_pos = text.index('"recipient":"') + len('"recipient":"')
        replacement = "0" if text[recipient_pos] != "0" else "1"
        forged = (text[:recipient_pos] + replacement + text[recipient_pos + 1:]).encode("ascii")
        with self.assertRaises(ValueError):
            hpke.open_response(forged, issuer_public=issuer.public_key(),
                               responder_public=responder.public_key(),
                               recipient_key=recipient, audience=AUDIENCE,
                               expected_request_wire=wire, now=NOW + 3)

    def test_recipient_mismatch_with_unchanged_digest_and_valid_signature(self):
        # A responder seals for a request payload binding recipient B, but the
        # digest still covers the exact wire binding recipient A: the Ed25519
        # signature is genuine and the digest is unchanged, yet the envelope
        # answers a request that named a different key. Both checks reject.
        issuer, responder, recipient, _public, wire, _envelope = _sealed()
        other_recipient = ECC.generate(curve="Curve25519")
        other_hex = other_recipient.public_key().export_key(format="raw").hex()
        foreign_payload = {**protocol._verify("request", wire, issuer.public_key()),
                           "recipient": other_hex}
        foreign = hpke.seal_response(
            snapshot=SNAPSHOT, request=foreign_payload, request_wire=wire,
            responder_key=responder, recipient_public=other_recipient.public_key(),
            audience=AUDIENCE, observed_at=NOW + 2)
        with self.assertRaises(ValueError):
            hpke.open_response(foreign, issuer_public=issuer.public_key(),
                               responder_public=responder.public_key(),
                               recipient_key=recipient, audience=AUDIENCE,
                               expected_request_wire=wire, now=NOW + 3)
        with self.assertRaises(ValueError):
            hpke.verify_envelope(foreign, issuer_public=issuer.public_key(),
                                 responder_public=responder.public_key(),
                                 audience=AUDIENCE,
                                 expected_request_wire=wire, now=NOW + 3)

    def test_future_observation_rejected_with_correct_keys(self):
        participants = _participants()
        issuer, responder, recipient, _public, wire, _env = _sealed(
            participants=participants)
        _, _, _, _, future_wire, future = _sealed(
            observed_at=NOW + 30, participants=participants)
        # All keys and signatures are correct; only observed_at is in the
        # future relative to verification time.
        with self.assertRaises(ValueError):
            hpke.open_response(future, issuer_public=issuer.public_key(),
                               responder_public=responder.public_key(),
                               recipient_key=recipient, audience=AUDIENCE,
                               expected_request_wire=future_wire, now=NOW + 3)
        with self.assertRaises(ValueError):
            hpke.verify_envelope(future, issuer_public=issuer.public_key(),
                                 responder_public=responder.public_key(),
                                 audience=AUDIENCE,
                                 expected_request_wire=future_wire, now=NOW + 3)
        self.assertEqual(hpke.open_response(
            future, issuer_public=issuer.public_key(),
            responder_public=responder.public_key(), recipient_key=recipient,
            audience=AUDIENCE, expected_request_wire=future_wire, now=NOW + 31),
            {"observed_at": NOW + 30, "snapshot": SNAPSHOT})

    def test_v1_request_without_recipient_still_valid_but_not_sealable(self):
        issuer, responder, recipient, public = _participants()
        wire = make_request(public, {**BASE, "operation": "palantir_box_summary"},
                            issuer.seed.hex(), NOW + 1)
        request = protocol._verify("request", wire, issuer.public_key())
        # Legacy V1 request shape is accepted by the protocol unchanged.
        self.assertNotIn("recipient", request)
        reply = protocol.process_request(
            wire, issuer_public=issuer.public_key(), responder_key=responder,
            audience=AUDIENCE, clock=lambda: NOW + 2,
            reserve=lambda rid, digest: True,
            fetch=lambda url: (_ for _ in ()).throw(AssertionError("unexpected network")),
            palantir_box_summary=lambda: SNAPSHOT)
        self.assertEqual(protocol.verify_response(
            reply, expected_request=wire, issuer_public=issuer.public_key(),
            responder_public=responder.public_key(), audience=AUDIENCE,
            now=NOW + 3), SNAPSHOT)
        # A sealed reply is never produced without a recipient binding.
        with self.assertRaises(ValueError):
            hpke.seal_response(snapshot=SNAPSHOT, request=request, request_wire=wire,
                               responder_key=responder,
                               recipient_public=recipient.public_key(),
                               audience=AUDIENCE, observed_at=NOW + 2)
        # verify_envelope requires the binding as well: a structurally valid,
        # genuinely signed envelope is still rejected for a V1 request.
        recipient_hex = recipient.public_key().export_key(format="raw").hex()
        foreign_payload = {**request, "recipient": recipient_hex}
        foreign = hpke.seal_response(snapshot=SNAPSHOT, request=foreign_payload,
                                     request_wire=wire, responder_key=responder,
                                     recipient_public=recipient.public_key(),
                                     audience=AUDIENCE, observed_at=NOW + 2)
        with self.assertRaises(ValueError):
            hpke.verify_envelope(foreign, issuer_public=issuer.public_key(),
                                 responder_public=responder.public_key(),
                                 audience=AUDIENCE,
                                 expected_request_wire=wire, now=NOW + 3)
        # Issuer rejects a malformed recipient binding at signing time.
        for bad in ("z" * 64, "a" * 63, 7):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    make_request(public, {**BASE, "operation": "palantir_box_summary",
                                          "recipient": bad},
                                 issuer.seed.hex(), NOW + 1)

    def test_binding_to_exact_signed_request(self):
        issuer, responder, recipient, public, wire, envelope = _sealed()
        other_wire = make_request(
            public, {**BASE, "request_id": "c" * 32,
                     "operation": "palantir_box_summary"},
            issuer.seed.hex(), NOW + 1)
        with self.assertRaises(ValueError):
            hpke.open_response(envelope, issuer_public=issuer.public_key(),
                               responder_public=responder.public_key(),
                               recipient_key=recipient, audience=AUDIENCE,
                               expected_request_wire=other_wire, now=NOW + 3)
        text = envelope.decode("ascii")
        digest_pos = text.index('"request_digest":"') + len('"request_digest":"')
        replacement = "1" if text[digest_pos] == "0" else "0"
        forged = (text[:digest_pos] + replacement + text[digest_pos + 1:]).encode("ascii")
        self.assertNotEqual(forged, envelope)
        with self.assertRaises(ValueError):
            hpke.verify_envelope(forged, issuer_public=issuer.public_key(),
                                 responder_public=responder.public_key(),
                                 audience=AUDIENCE,
                                 expected_request_wire=wire, now=NOW + 3)

    def test_expired_request_and_future_observation_rejected(self):
        issuer, responder, recipient, _public, wire, envelope = _sealed()
        with self.assertRaises(ValueError):
            hpke.open_response(envelope, issuer_public=issuer.public_key(),
                               responder_public=responder.public_key(),
                               recipient_key=recipient, audience=AUDIENCE,
                               expected_request_wire=wire, now=BASE["expires_at"] + 1)
        participants = _participants()
        _, _, _, _, future_wire, future = _sealed(
            observed_at=NOW + 30, participants=participants)
        with self.assertRaises(ValueError):
            hpke.open_response(future, issuer_public=participants[0].public_key(),
                               responder_public=participants[1].public_key(),
                               recipient_key=participants[2], audience=AUDIENCE,
                               expected_request_wire=future_wire, now=NOW + 3)

    def test_historical_verification_without_key_never_presented_as_current(self):
        issuer, responder, recipient, _public, wire, envelope = _sealed()
        verified = hpke.verify_historical_envelope(
            envelope, issuer_public=issuer.public_key(),
            responder_public=responder.public_key(), audience=AUDIENCE,
            expected_request_wire=wire, now=NOW + 3)
        self.assertEqual(verified, {"observed_at": NOW + 2, "fresh": False,
                                    "recipient": recipient.public_key().export_key(format="raw").hex(),
                                    "operation": "palantir_box_summary"})
        with self.assertRaises(ValueError):
            hpke.verify_historical_envelope(
                envelope, issuer_public=issuer.public_key(),
                responder_public=responder.public_key(), audience=AUDIENCE,
                expected_request_wire=wire, now=NOW + 1)

    def test_structural_garbage_rejected_without_fallback(self):
        issuer, responder, recipient, _public, wire, envelope = _sealed()
        for bad in (b"", b"{}", envelope[:100], envelope + b" ",
                    envelope.replace(b'"version":1', b'"version":2', 1)):
            with self.subTest(bad=bad[:20]):
                with self.assertRaises(ValueError):
                    hpke.open_response(bad, issuer_public=issuer.public_key(),
                                       responder_public=responder.public_key(),
                                       recipient_key=recipient, audience=AUDIENCE,
                                       expected_request_wire=wire, now=NOW + 3)
                with self.assertRaises(ValueError):
                    hpke.verify_envelope(bad, issuer_public=issuer.public_key(),
                                         responder_public=responder.public_key(),
                                         audience=AUDIENCE,
                                         expected_request_wire=wire, now=NOW + 3)

    def test_plaintext_bound_is_enforced(self):
        from unittest.mock import patch
        issuer, responder, recipient, public = _participants()
        recipient_hex = recipient.public_key().export_key(format="raw").hex()
        wire = make_request(
            public, {**BASE, "operation": "palantir_box_summary",
                     "recipient": recipient_hex}, issuer.seed.hex(), NOW + 1)
        request = protocol._verify("request", wire, issuer.public_key())
        counts = {f"STATUS_{i:02d}_" + "X" * 38: 1 for i in range(16)}
        huge = {"state": "OBSERVED", "pattern": "IKIGAI_BOX",
                "scanned_all_patterns": 16, "counts": counts,
                "admission": {"scope": "IKIGAI_BOX_ALL_MODES_SAMPLED_PAPER_AUTO_WAIT",
                              "sample_count": 16, "truncated": False,
                              "wait_reasons": {"SYMBOL_OWNED": 1}}}
        sealed = hpke.seal_response(snapshot=huge, request=request, request_wire=wire,
                                    responder_key=responder,
                                    recipient_public=recipient.public_key(),
                                    audience=AUDIENCE, observed_at=NOW + 2)
        self.assertLessEqual(len(sealed), protocol.MAX_WIRE)
        with patch.object(hpke, "MAX_PLAINTEXT", 64):
            with self.assertRaises(ValueError):
                hpke.seal_response(snapshot=SNAPSHOT, request=request, request_wire=wire,
                                   responder_key=responder,
                                   recipient_public=recipient.public_key(),
                                   audience=AUDIENCE, observed_at=NOW + 2)


if __name__ == "__main__":
    unittest.main()
