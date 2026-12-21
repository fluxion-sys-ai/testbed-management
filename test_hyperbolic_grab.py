#!/usr/bin/env python3
"""Offline tests for hyperbolic_grab.py against a fake Hyperbolic API (no network, no real key)."""
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

import hyperbolic_grab as hg

B300_IB = {"machineType": "bare-metal", "enabled": True, "region": "us-central-1", "gpuType": "b300", "gpuCount": 16,
           "connectionType": "infiniband", "totalAvailable": 16, "costPerHourCents": 9000, "spotOnly": False,
           "nodes": [{"gpuCount": 8}, {"gpuCount": 8}]}


class Fake(BaseHTTPRequestHandler):
    state = {}

    def log_message(self, *a):
        pass

    def _send(self, code, obj=None):
        body = json.dumps(obj).encode() if obj is not None else b""
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        s = Fake.state
        s.setdefault("gets", []).append(self.path)
        s.setdefault("auth", []).append(self.headers.get("Authorization"))
        if self.path.startswith("/v2/on-demand/rental-options"):
            return self._send(200, s.get("options", []))
        if self.path.startswith("/v2/on-demand/rentals/active"):
            return self._send(200, {"items": s.get("rentals", []), "total": len(s.get("rentals", [])),
                                    "page": 1, "pageSize": 100, "totalPages": 1})
        self._send(404, {"message": "nf"})

    def do_POST(self):
        s = Fake.state
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        if self.path == "/v2/on-demand/rentals":
            s.setdefault("creates", []).append(body)
            mode = s.get("create_mode", "ok")
            rental = {"rentalId": f"r{len(s['creates'])}", "label": body.get("label"), "rentalType": body["rentalType"],
                      "gpuType": body["gpuType"], "gpuCount": body["gpuCount"], "region": body.get("region"),
                      "connectionType": "infiniband", "startedAt": "2026-12-21T00:00:00Z",
                      "sshEndpoints": [{"host": "203.0.113.10", "port": 22, "user": "ubuntu"}],
                      "networkInterfaces": [{"privateIp": "10.0.0.5"}, {"privateIp": "10.0.0.6"}]}
            if mode == "refuse":
                return self._send(400, {"message": "no capacity", "code": "BAD_REQUEST"})
            if mode in ("accept-then-500", "accept-then-drop"):
                s.setdefault("rentals", []).append(rental)   # it was created...
                if mode == "accept-then-500":
                    return self._send(500, {"message": "internal"})
                self.close_connection = True                   # ...but the reply is lost
                return
            if mode == "500-not-created":
                return self._send(500, {"message": "internal"})
            s.setdefault("rentals", []).append(rental)
            return self._send(200, rental)
        self._send(404, {"message": "nf"})


class GrabTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = HTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        hg.BASE_URL = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        Fake.state = {"options": [], "rentals": []}
        hg._KEY["value"] = "test-key"
        hg.RECONCILE_SECONDS = 1
        self.sleep = mock.patch("hyperbolic_grab.time.sleep", lambda s: None).start()
        self.addCleanup(mock.patch.stopall)

    def args(self, *extra):
        return hg.parse_args(["grab", "--name", "fx", "--rdma", *extra])

    # matching
    def test_matches_b300_ib_pair(self):
        self.assertTrue(hg.matches(B300_IB, self.args()))

    def test_rejects_wrong_gpu_or_no_rdma_or_short_capacity(self):
        a = self.args()
        self.assertFalse(hg.matches({**B300_IB, "gpuType": "b200"}, a))
        self.assertFalse(hg.matches({**B300_IB, "connectionType": "ethernet"}, a))
        self.assertTrue(hg.matches({**B300_IB, "connectionType": "ethernet", "ethernetVariant": "rocev2"}, a))
        self.assertFalse(hg.matches({**B300_IB, "totalAvailable": 8}, a))
        self.assertFalse(hg.matches({**B300_IB, "enabled": False}, a))
        self.assertFalse(hg.matches({**B300_IB, "spotOnly": True}, a))

    def test_single_node_shape_needs_allow_multi_option(self):
        one = {**B300_IB, "gpuCount": 8, "nodes": [{"gpuCount": 8}], "totalAvailable": 24}
        self.assertFalse(hg.matches(one, self.args()))
        self.assertTrue(hg.matches(one, self.args("--allow-multi-option")))

    def test_cost_cap(self):
        self.assertFalse(hg.matches(B300_IB, self.args("--max-cost-cents-per-hour", "5000")))

    def test_per_gpu_cost_cap(self):
        # B300_IB: 9000 cents/h for 16 GPUs = 562.5 cents per GPU-hour
        self.assertTrue(hg.matches(B300_IB, self.args("--max-cost-cents-per-gpu-hour", "1000")))
        self.assertFalse(hg.matches({**B300_IB, "costPerHourCents": 16001}, self.args("--max-cost-cents-per-gpu-hour", "1000")))
        self.assertTrue(hg.matches({**B300_IB, "costPerHourCents": 16000}, self.args("--max-cost-cents-per-gpu-hour", "1000")))

    def test_invalid_price_rejected_when_capped(self):
        a = self.args("--max-cost-cents-per-gpu-hour", "1000")
        no_price = {k: v for k, v in B300_IB.items() if k != "costPerHourCents"}
        self.assertFalse(hg.matches(no_price, a))
        for bad in (float("nan"), float("inf"), -1, "900", None, True):
            self.assertFalse(hg.matches({**B300_IB, "costPerHourCents": bad}, a), bad)
        self.assertFalse(hg.matches({**B300_IB, "costPerHourCents": -5}, self.args("--max-cost-cents-per-hour", "20000")))

    def _reply(self, reply):
        Fake.state["options"] = [B300_IB]
        posts = []

        def fake_create(body):
            posts.append(body)
            return reply
        with mock.patch("hyperbolic_grab.create_rental", fake_create):
            with self.assertRaises(SystemExit) as cm:
                hg.cmd_grab(self.args())
        return posts, cm.exception.code

    def test_null_list_or_idless_success_reply_reconciles_never_reposts(self):
        for reply in (None, [], [{"rentalId": "x"}], {}, {"rentalId": ""}, {"rentalId": 5}):
            Fake.state["rentals"] = []
            posts, code = self._reply(reply)
            self.assertEqual(len(posts), 1, reply)
            self.assertEqual(code, 3, reply)

    def test_unusable_reply_adopts_when_label_appears(self):
        Fake.state["options"] = [B300_IB]
        posts = []

        def fake_create(body):
            posts.append(body)
            Fake.state["rentals"] = [{"rentalId": "late", "label": body["label"], "startedAt": "t",
                                      "sshEndpoints": [{"host": "h", "port": 22, "user": "ubuntu"}]}]
            return None
        with mock.patch("hyperbolic_grab.create_rental", fake_create):
            hg.cmd_grab(self.args())
        self.assertEqual(len(posts), 1)

    def test_non_finite_or_negative_caps_rejected_at_parse(self):
        for flag in ("--max-cost-cents-per-hour", "--max-cost-cents-per-gpu-hour"):
            for bad in ("nan", "NaN", "inf", "-inf", "-1", "abc"):
                with self.assertRaises(SystemExit, msg=f"{flag} {bad}"):
                    hg.parse_args(["grab", "--name", "fx", flag, bad])
            self.assertEqual(getattr(hg.parse_args(["grab", "--name", "fx", flag, "0"]), flag[2:].replace("-", "_")), 0.0)

    def test_bare_metal_gpu_count_multiple_of_8(self):
        with self.assertRaises(SystemExit):
            hg.parse_args(["grab", "--name", "fx", "--gpu-count", "12"])

    # grab flow
    def test_grab_rents_once_with_label_and_ib(self):
        Fake.state["options"] = [B300_IB]
        hg.cmd_grab(self.args("--ssh-key-id", "7"))
        c = Fake.state["creates"]
        self.assertEqual(len(c), 1)
        self.assertEqual(c[0]["label"], "fx-001")
        self.assertEqual(c[0]["networkType"], "infiniband")
        self.assertEqual(c[0]["gpuCount"], 16)
        self.assertEqual(c[0]["gpuType"], "b300")
        self.assertEqual(c[0]["sshPublicKeyIds"], [7])
        self.assertTrue(all(h == "Bearer test-key" for h in Fake.state["auth"]))

    def test_dry_run_never_posts(self):
        Fake.state["options"] = [B300_IB]
        hg.cmd_grab(self.args("--dry-run"))
        self.assertNotIn("creates", Fake.state)

    def test_existing_rental_stops_before_any_create(self):
        Fake.state["options"] = [B300_IB]
        Fake.state["rentals"] = [{"rentalId": "old", "label": "fx-001"}]
        with self.assertRaises(SystemExit) as cm:
            hg.cmd_grab(self.args())
        self.assertEqual(cm.exception.code, 4)
        self.assertNotIn("creates", Fake.state)

    def test_refusal_keeps_polling_then_rents(self):
        Fake.state["options"] = [B300_IB]
        Fake.state["create_mode"] = "refuse"
        calls = {"n": 0}
        real = hg.create_rental

        def flip(body):
            calls["n"] += 1
            if calls["n"] == 2:
                Fake.state["create_mode"] = "ok"
            return real(body)
        with mock.patch("hyperbolic_grab.create_rental", flip):
            hg.cmd_grab(self.args())
        self.assertEqual(len(Fake.state["creates"]), 2)   # refused once, then exactly one rental
        self.assertEqual(len([r for r in Fake.state["rentals"]]), 1)

    def test_accept_then_500_adopts_and_never_reposts(self):
        Fake.state["options"] = [B300_IB]
        Fake.state["create_mode"] = "accept-then-500"
        hg.cmd_grab(self.args())
        self.assertEqual(len(Fake.state["creates"]), 1)
        self.assertEqual(len(Fake.state["rentals"]), 1)

    def test_accept_then_drop_adopts_and_never_reposts(self):
        Fake.state["options"] = [B300_IB]
        Fake.state["create_mode"] = "accept-then-drop"
        hg.cmd_grab(self.args())
        self.assertEqual(len(Fake.state["creates"]), 1)
        self.assertEqual(len(Fake.state["rentals"]), 1)

    def test_unknown_outcome_not_found_stops_exit_3(self):
        Fake.state["options"] = [B300_IB]
        Fake.state["create_mode"] = "500-not-created"
        with self.assertRaises(SystemExit) as cm:
            hg.cmd_grab(self.args())
        self.assertEqual(cm.exception.code, 3)
        self.assertEqual(len(Fake.state["creates"]), 1)

    def test_no_match_never_posts(self):
        Fake.state["options"] = [{**B300_IB, "gpuType": "h100"}]
        n = {"i": 0}
        real = hg.list_options

        def bounded():
            n["i"] += 1
            if n["i"] > 3:
                raise KeyboardInterrupt
            return real()
        with mock.patch("hyperbolic_grab.list_options", bounded):
            with self.assertRaises(KeyboardInterrupt):
                hg.cmd_grab(self.args())
        self.assertNotIn("creates", Fake.state)

    def test_api_key_never_printed(self):
        Fake.state["options"] = [B300_IB]
        with mock.patch("builtins.print") as p:
            hg.cmd_grab(self.args())
        out = " ".join(str(c) for c in p.call_args_list)
        self.assertNotIn("test-key", out)


if __name__ == "__main__":
    unittest.main()
