"""Trusted issuer compatibility: fixed, signed, read-only Palantir operation."""
import hashlib
import os
import unittest
from unittest.mock import patch
from Crypto.PublicKey import ECC
from Crypto.Signature import eddsa
from tools import github_diagnostic_issuer as issuer_module
from tools.github_diagnostic_issuer import make_request
from tools import github_diagnostic_protocol as protocol


class TrustedPalantirIssuerTests(unittest.TestCase):
    def setUp(self):
        self.issuer = ECC.generate(curve="Ed25519")
        self.responder = ECC.generate(curve="Ed25519")
        self.audience = "a" * 32
        self.public = {
            "audience": self.audience,
            "issuer_public": self.issuer.public_key().export_key(format="raw").hex(),
            "responder_public": self.responder.public_key().export_key(format="raw").hex()}
        self.request = {"request_id": "b" * 32, "issued_at": 1800000000,
                        "expires_at": 1800000060, "operation": "palantir_box_summary"}

    def test_signed_roundtrip_and_fail_closed(self):
        wire = make_request(self.public, self.request, self.issuer.seed.hex(), 1800000001)
        with self.assertRaisesRegex(ValueError, "reader unavailable"):
            protocol.process_request(
                wire, issuer_public=self.issuer.public_key(), responder_key=self.responder,
                audience=self.audience, clock=lambda: 1800000002,
                reserve=lambda *_: True, fetch=lambda *_: {})
        reply = protocol.process_request(
            wire, issuer_public=self.issuer.public_key(), responder_key=self.responder,
            audience=self.audience, clock=lambda: 1800000002,
            reserve=lambda *_: True, fetch=lambda *_: {},
            palantir_box_summary=lambda: {"state": "UNKNOWN"})
        self.assertEqual(protocol.verify_response(
            reply, expected_request=wire, issuer_public=self.issuer.public_key(),
            responder_public=self.responder.public_key(), audience=self.audience,
            now=1800000003), {"state": "UNKNOWN"})

    def test_observed_aggregate_is_signed_and_private_fields_rejected(self):
        wire = make_request(self.public, self.request, self.issuer.seed.hex(), 1800000001)
        aggregate = {
            "state": "OBSERVED", "pattern": "IKIGAI_BOX",
            "scanned_all_patterns": 3, "counts": {"APPROVED": 2},
            "admission": {
                "scope": "IKIGAI_BOX_ALL_MODES_SAMPLED_PAPER_AUTO_WAIT",
                "sample_count": 2, "truncated": False,
                "wait_reasons": {"SYMBOL_OWNED": 1}}}
        def respond(snapshot):
            return protocol.process_request(
                wire, issuer_public=self.issuer.public_key(), responder_key=self.responder,
                audience=self.audience, clock=lambda: 1800000002,
                reserve=lambda *_: True, fetch=lambda *_: {},
                palantir_box_summary=lambda: snapshot)
        reply = respond(aggregate)
        self.assertEqual(protocol.verify_response(
            reply, expected_request=wire, issuer_public=self.issuer.public_key(),
            responder_public=self.responder.public_key(), audience=self.audience,
            now=1800000003), aggregate)
        for unsafe in ({**aggregate, "candidate_id": "private"},
                       {**aggregate, "counts": {"APPROVED": 4}},
                       {**aggregate, "admission": {
                           **aggregate["admission"], "wait_reasons": {"SYMBOL_OWNED": 3}}}):
            with self.subTest(unsafe=unsafe), self.assertRaises(ValueError):
                respond(unsafe)

    def test_rejects_commands_and_unbounded_query(self):
        for operation in ("start", "sql", "owner_status"):
            with self.subTest(operation=operation), self.assertRaises(ValueError):
                make_request(self.public, {**self.request, "operation": operation},
                             self.issuer.seed.hex(), 1800000001)
        with self.assertRaises(ValueError):
            make_request(self.public, {**self.request, "query": "SELECT * FROM robot_candidates"},
                         self.issuer.seed.hex(), 1800000001)



    def test_signed_pin_status_and_rejects_private_fields(self):
        request = {**self.request, "operation": "palantir_pin_status"}
        wire = make_request(self.public, request, self.issuer.seed.hex(), 1800000001)
        for state in ("MATCHED", "MISMATCH", "DISABLED", "UNCONFIGURED", "UNPROVEN"):
            with self.subTest(state=state):
                reply = protocol.process_request(
                    wire, issuer_public=self.issuer.public_key(), responder_key=self.responder,
                    audience=self.audience, clock=lambda: 1800000002,
                    reserve=lambda *_: True, fetch=lambda *_: {},
                    palantir_pin_status=lambda: {"state": state})
                self.assertEqual(protocol.verify_response(
                    reply, expected_request=wire, issuer_public=self.issuer.public_key(),
                    responder_public=self.responder.public_key(), audience=self.audience,
                    now=1800000002), {"state": state})
        with self.assertRaises(ValueError):
            protocol.process_request(
                wire, issuer_public=self.issuer.public_key(), responder_key=self.responder,
                audience=self.audience, clock=lambda: 1800000002,
                reserve=lambda *_: True, fetch=lambda *_: {},
                palantir_pin_status=lambda: {"state": "MATCHED", "config": "SECRET"})


class TrustedWindowsIssuerTests(unittest.TestCase):
    NOW = 1800000001

    def setUp(self):
        # Public deterministic test-only keys. Stable fixture was generated
        # from merged c9a77f332630c73513b95f3ec75892facd0eaa14.
        self.issuer = eddsa.import_private_key(bytes.fromhex("01"*32))
        self.pc = eddsa.import_private_key(bytes.fromhex("02"*32))
        self.vps = eddsa.import_private_key(bytes.fromhex("03"*32))
        def public(key):
            return key.public_key().export_key(format="raw").hex()
        self.vps_pin = dict(audience="a"*32, issuer_public=public(self.issuer),
                            responder_public=public(self.vps))
        self.pc_pin = dict(audience="c"*32, issuer_public=public(self.issuer),
                           responder_public=public(self.pc))
        self.request = dict(operation="palantir_native_entry", request_id="b"*32,
                            issued_at=1800000000, expires_at=1800000060)
        self.snapshot = dict(state="OBSERVED", build_sha="f"*40,
                             start_ms=1799999820000, end_ms=1800000001000,
                             completed_intervals=3, gaps=0,
                             top_counts={"window_unproven":10},
                             boundary_counts={"commit_quote_book_unavailable":2},
                             other_top_count=1, other_boundary_count=0,
                             unattributed=0, limited=False)

    def issue(self, pin=None, request=None):
        return make_request(self.vps_pin, self.request if request is None else request,
                            self.issuer.seed.hex(), self.NOW, pc_public=pin)

    def respond(self, request, responder=None, snapshot=None):
        return protocol.process_request(
            request, issuer_public=self.issuer.public_key(), responder_key=responder or self.pc,
            audience=self.pc_pin["audience"], clock=lambda: self.NOW+1,
            reserve=lambda *_: True, fetch=lambda *_: self.fail("unexpected fetch"),
            native_entry=lambda: self.snapshot if snapshot is None else snapshot)

    def verify(self, request, response, **kwargs):
        return issuer_module.verify_pc_reply(
            self.vps_pin, self.pc_pin, expected_request=request, wire=response,
            now=kwargs.get("now", self.NOW+2))

    def test_exact_stable_wire_and_signed_response_compatibility(self):
        request = self.issue(self.pc_pin)
        response = self.respond(request)
        self.assertEqual(hashlib.sha256(request).hexdigest(),
                         "0c3e2232a1aa73f2657c7ca2778776b8f4dd9f0ba4fea7c3bef8958a6e43e500")
        self.assertEqual(hashlib.sha256(response).hexdigest(),
                         "4e12f5ac5b72626a603d308494000162f736610a6bdad2206e7e55928a42bf69")
        self.assertEqual(self.verify(request,response), self.snapshot)

    def test_missing_and_conflicting_pc_pins_refuse_before_sign(self):
        for bad in (None, {}, self.vps_pin,
                    self.pc_pin | {"audience":protocol.VPS_DIAGNOSTIC_AUDIENCE},
                    self.pc_pin | {"responder_public":self.vps_pin["responder_public"]},
                    self.pc_pin | {"issuer_public":self.vps_pin["responder_public"]},
                    self.pc_pin | {"responder_public":"ff"*32},
                    self.pc_pin | {"secret":"not-public"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.issue(bad)

    def test_existing_operations_keep_exact_original_route(self):
        for operation in ("observe","paper_activity","palantir_box_summary","palantir_pin_status"):
            with self.subTest(operation=operation):
                request = self.request | {"operation":operation}
                if operation == "observe":
                    del request["operation"]
                actual = self.issue(self.pc_pin, request)
                expected = protocol.sign_request(
                    dict(request, version=1, operation=operation, audience=self.vps_pin["audience"]),
                    issuer_key=self.issuer, audience=self.vps_pin["audience"], now=self.NOW)
                self.assertEqual(actual, expected)
        owner = {k:v for k,v in self.request.items() if k != "operation"}
        owner.update(owner_request_id="d"*32, owner_action="stop", target_sha="e"*40)
        actual = self.issue(self.pc_pin, owner)
        self.assertEqual(protocol._verify("request",actual,self.issuer.public_key())["audience"],
                         self.vps_pin["audience"])

    def test_no_arbitrary_query_or_vps_signed_reply_accepted(self):
        for extra in ({"operation":"start"}, {"query":"SELECT 1"}, {"audience":"e"*32},
                      {"owner_action":"stop"}, {"url":"http://127.0.0.1:8765/api/health"}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                self.issue(self.pc_pin,self.request | extra)
        request=self.issue(self.pc_pin)
        bad=self.respond(request,responder=self.vps)
        with self.assertRaises(ValueError):
            self.verify(request,bad)
        good=self.respond(request)
        with self.assertRaises(ValueError):
            self.verify(request,good,now=1800000061)
        with self.assertRaises(ValueError):
            self.respond(request,snapshot=self.snapshot | {"raw":"PRIVATE"})

    def test_sealed_bundle_is_signed_only_for_pinned_pc(self):
        recipient = ECC.generate(curve="Curve25519").public_key().export_key(format="raw").hex()
        bundle = self.request | {"operation": "palantir_bundle", "recipient": recipient,
                                 "bundle_id": "d" * 32, "bundle_page": 0}
        wire = self.issue(self.pc_pin, bundle)
        claims = protocol._verify("request", wire, self.issuer.public_key())
        self.assertEqual(claims, dict(bundle, version=1, audience=self.pc_pin["audience"]))
        for bad in (None, self.vps_pin, self.pc_pin | {"responder_public": self.vps_pin["responder_public"]}):
            with self.assertRaises(ValueError):
                self.issue(bad, bundle)
        for field in ("recipient", "bundle_id"):
            invalid = dict(bundle)
            del invalid[field]
            with self.assertRaises(ValueError):
                self.issue(self.pc_pin, invalid)
        for change in ({"recipient": "x"}, {"bundle_page": 8}, {"bundle_page": True},
                       {"operation": "paper_activity"}, {"query": "SELECT 1"}):
            with self.assertRaises(ValueError):
                self.issue(self.pc_pin, bundle | change)
        with self.assertRaises(ValueError):
            protocol.process_request(
                wire, issuer_public=self.issuer.public_key(), responder_key=self.pc,
                audience=self.pc_pin["audience"], clock=lambda: self.NOW,
                reserve=lambda *_: self.fail("issuer branch consumed sealed request"),
                fetch=lambda *_: self.fail("issuer branch read runtime"))
        with self.assertRaisesRegex(ValueError, "requires sealed envelope"):
            protocol.verify_response(b"plaintext", expected_request=wire,
                issuer_public=self.issuer.public_key(), responder_public=self.pc.public_key(),
                audience=self.pc_pin["audience"], now=self.NOW)

    def test_inventory_is_recipient_bound_and_read_only(self):
        recipient = ECC.generate(curve="Curve25519").public_key().export_key(format="raw").hex()
        inventory = self.request | {"operation": "palantir_sync_inventory", "recipient": recipient}
        wire = self.issue(self.pc_pin, inventory)
        self.assertEqual(protocol._verify("request", wire, self.issuer.public_key()),
                         dict(inventory, version=1, audience=self.pc_pin["audience"]))
        for bad in (None, self.vps_pin):
            with self.assertRaises(ValueError):
                self.issue(bad, inventory)
        missing = dict(inventory)
        del missing["recipient"]
        for invalid in (missing, inventory | {"recipient": "x"},
                        inventory | {"query": "SELECT 1"},
                        inventory | {"operation": "palantir_sync_prepare"},
                        inventory | {"operation": "palantir_sync_apply"}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.issue(self.pc_pin, invalid)
        with self.assertRaises(ValueError):
            protocol.sign_request(dict(inventory, version=1, audience=protocol.VPS_DIAGNOSTIC_AUDIENCE),
                                  issuer_key=self.issuer, audience=protocol.VPS_DIAGNOSTIC_AUDIENCE,
                                  now=self.NOW)
        with self.assertRaisesRegex(ValueError, "requires sealed envelope"):
            protocol.verify_response(b"plaintext", expected_request=wire,
                issuer_public=self.issuer.public_key(), responder_public=self.pc.public_key(),
                audience=self.pc_pin["audience"], now=self.NOW)

    def test_main_publishes_sealed_bundle_via_pc_pin_only(self):
        recipient = ECC.generate(curve="Curve25519").public_key().export_key(format="raw").hex()
        bundle = self.request | {"operation": "palantir_bundle", "recipient": recipient,
                                 "bundle_id": "d" * 32}
        env = {"GITHUB_REPOSITORY": "svobodaXXI/BybitScanner",
               "GITHUB_REF": "refs/heads/diagnostic-issuer", "GITHUB_EVENT_NAME": "push",
               "DIAGNOSTIC_ISSUER_SEED": self.issuer.seed.hex(),
               "DIAGNOSTIC_GITHUB_TOKEN": "test-only"}
        pins = {issuer_module.PUBLIC: self.vps_pin, issuer_module.REQUEST: bundle,
                issuer_module.PC_PUBLIC: self.pc_pin}
        with patch.dict(os.environ, env, clear=True), patch.object(
                issuer_module, "_object", side_effect=pins.__getitem__), patch.object(
                issuer_module.time, "time", return_value=self.NOW), patch.object(
                issuer_module, "publish") as publish, patch("builtins.print"):
            self.assertEqual(issuer_module.main(), 0)
            publish.assert_called_once_with(self.issue(self.pc_pin, bundle), "test-only")
        del pins[issuer_module.PC_PUBLIC]
        with patch.dict(os.environ, env, clear=True), patch.object(
                issuer_module, "_object", side_effect=pins.__getitem__), patch.object(
                issuer_module, "publish") as publish, patch("builtins.print") as output:
            self.assertEqual(issuer_module.main(), 2)
            publish.assert_not_called()
            output.assert_called_once_with("SIGNED_OBSERVATION_REQUEST_BLOCKED stage=PC_PIN")

    def test_main_reads_pc_pin_only_for_pc_operation_and_never_falls_back(self):
        env={"GITHUB_REPOSITORY":"svobodaXXI/BybitScanner",
             "GITHUB_REF":"refs/heads/diagnostic-issuer","GITHUB_EVENT_NAME":"push",
             "DIAGNOSTIC_ISSUER_SEED":self.issuer.seed.hex(),"DIAGNOSTIC_GITHUB_TOKEN":"test-only"}
        def objects(path):
            if path == issuer_module.PUBLIC:
                return self.vps_pin
            if path == issuer_module.REQUEST:
                return self.request
            if path == issuer_module.PC_PUBLIC:
                raise FileNotFoundError("missing pin")
            self.fail("unexpected read")
        with patch.dict(os.environ,env,clear=True), patch.object(issuer_module,"_object",side_effect=objects),                 patch.object(issuer_module,"publish") as publish, patch("builtins.print") as output:
            self.assertEqual(issuer_module.main(),2)
            publish.assert_not_called()
            output.assert_called_once_with("SIGNED_OBSERVATION_REQUEST_BLOCKED stage=PC_PIN")
        pins={issuer_module.PUBLIC:self.vps_pin, issuer_module.REQUEST:self.request,
              issuer_module.PC_PUBLIC:self.pc_pin}
        with patch.dict(os.environ,env,clear=True), patch.object(issuer_module,"_object",side_effect=pins.__getitem__),                 patch.object(issuer_module.time,"time",return_value=self.NOW), patch.object(issuer_module,"publish") as publish, patch("builtins.print"):
            self.assertEqual(issuer_module.main(),0)
            publish.assert_called_once_with(self.issue(self.pc_pin),"test-only")
        def old_objects(path):
            if path == issuer_module.PUBLIC:
                return self.vps_pin
            if path == issuer_module.REQUEST:
                return self.request | {"operation":"paper_activity"}
            self.fail("VPS operation touched PC pin")
        with patch.dict(os.environ,env,clear=True), patch.object(issuer_module,"_object",side_effect=old_objects),                 patch.object(issuer_module.time,"time",return_value=self.NOW), patch.object(issuer_module,"publish") as publish, patch("builtins.print"):
            self.assertEqual(issuer_module.main(),0)
            wire=publish.call_args.args[0]
            self.assertEqual(protocol._verify("request",wire,self.issuer.public_key())["audience"],
                             self.vps_pin["audience"])


if __name__ == "__main__":
    unittest.main()
