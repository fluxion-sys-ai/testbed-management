#!/usr/bin/env python3
"""Offline tests for hyperbolic_grab.py against a fake Hyperbolic API (loopback only, no real key)."""
import io
import json
import os
import shutil
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

import hyperbolic_grab as hg

KEY = "test-key-0123456789abcdef"
B300_IB = {"machineType": "bare-metal", "enabled": True, "region": "us-central-1", "gpuType": "b300", "gpuCount": 16,
           "connectionType": "infiniband", "totalAvailable": 16, "costPerHourCents": 9000, "spotOnly": False,
           "nodes": [{"gpuCount": 8}]}


class Fake(BaseHTTPRequestHandler):
    state = {}

    def log_message(self, *a):
        pass

    def _send(self, code, obj=None, headers=None):
        body = json.dumps(obj).encode() if obj is not None else b""
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        s = Fake.state
        s.setdefault("auth", []).append(self.headers.get("Authorization"))
        if self.path.startswith("/v2/on-demand/rental-options"):
            hook = s.get("on_options")
            if hook:
                hook(s)
            return self._send(200, s.get("options", []))
        if self.path.startswith("/v2/on-demand/rentals/active"):
            if s.get("bad_envelope"):
                return self._send(200, {})
            items = s.get("rentals", [])
            return self._send(200, {"items": items, "total": len(items), "page": 1, "pageSize": 100, "totalPages": 1})
        self._send(404, {"message": "nf"})

    def do_POST(self):
        s = Fake.state
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        if self.path != "/v2/on-demand/rentals":
            return self._send(404, {"message": "nf"})
        s.setdefault("creates", []).append(body)
        mode = s.get("create_mode", "ok")
        rental = {"rentalId": f"r{len(s['creates'])}", "label": body.get("label"), "rentalType": body["rentalType"],
                  "gpuType": body["gpuType"], "gpuCount": body["gpuCount"], "region": body.get("region"),
                  "connectionType": "infiniband", "startedAt": "2026-12-21T00:00:00Z",
                  "sshEndpoints": [{"host": "203.0.113.10", "port": 22, "user": "ubuntu"}],
                  "networkInterfaces": [{"privateIp": "10.0.0.5"}, {"privateIp": "10.0.0.6"}]}
        if mode == "refuse":
            return self._send(400, {"message": "no capacity", "code": "BAD_REQUEST"})
        if mode == "echo-auth":
            return self._send(400, {"message": "bad auth " + str(self.headers.get("Authorization"))})
        if mode in ("accept-then-500", "accept-then-drop", "accept-then-303"):
            s.setdefault("rentals", []).append(rental)
            if mode == "accept-then-500":
                return self._send(500, {"message": "internal"})
            if mode == "accept-then-303":
                return self._send(303, {"message": "see other"}, {"Location": "/after-redirect"})
            self.close_connection = True
            return
        if mode == "500-not-created":
            return self._send(500, {"message": "internal"})
        if mode == "terminated":
            rental = {**rental, "terminatedAt": "2026-12-21T00:01:00Z", "terminationReason": "host failure",
                      "sshEndpoints": []}
        s.setdefault("rentals", []).append(rental)
        return self._send(200, rental)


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
        hg._KEY["value"] = KEY
        hg.RECONCILE_SECONDS = 1
        self.state_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.state_dir, True)
        mock.patch("hyperbolic_grab.time.sleep", lambda s: None).start()
        self.addCleanup(mock.patch.stopall)

    def args(self, *extra):
        return hg.parse_args(["grab", "--name", "fx", "--rdma", "--state-dir", self.state_dir, *extra])

    def grab(self, *extra):
        out = io.StringIO()
        with redirect_stdout(out):
            hg.cmd_grab(self.args(*extra))
        return out.getvalue()

    def outcomes(self, text):
        return [l.split()[1] for l in text.splitlines() if l.startswith("OUTCOME ")]

    # ---- matching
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
        self.assertFalse(hg.matches({**B300_IB, "connectionType": "nvlink-only"}, a))

    def test_single_node_shape_needs_allow_multi_option(self):
        one = {**B300_IB, "gpuCount": 8, "totalAvailable": 24}
        self.assertFalse(hg.matches(one, self.args()))
        self.assertTrue(hg.matches(one, self.args("--allow-multi-option")))

    def test_cost_caps_use_total_for_requested_gpus(self):
        self.assertFalse(hg.matches(B300_IB, self.args("--max-cost-cents-per-hour", "5000")))
        self.assertTrue(hg.matches(B300_IB, self.args("--max-cost-cents-per-hour", "9000")))

    def test_smaller_option_never_matches_under_a_cap(self):
        """Review: 8 GPUs at 6,000 and 16 at 18,000, cap 15,000: the create (16 GPUs) cannot pick the cheap units."""
        small = {**B300_IB, "gpuCount": 8, "costPerHourCents": 6000, "totalAvailable": 24}
        full = {**B300_IB, "costPerHourCents": 18000, "totalAvailable": 24}
        for caps in (("--max-cost-cents-per-hour", "15000"), ("--max-cost-cents-per-gpu-hour", "1000")):
            a = self.args("--allow-multi-option", *caps)
            self.assertEqual((hg.matches(small, a), hg.matches(full, a)), (False, False), caps)
        self.assertTrue(hg.matches(small, self.args("--allow-multi-option")))   # no cap: allowed

    def test_per_gpu_cost_cap(self):
        a = self.args("--max-cost-cents-per-gpu-hour", "1000")
        self.assertTrue(hg.matches(B300_IB, a))
        self.assertFalse(hg.matches({**B300_IB, "costPerHourCents": 16001}, a))
        self.assertTrue(hg.matches({**B300_IB, "costPerHourCents": 16000}, a))

    def test_invalid_price_rejected_when_capped(self):
        a = self.args("--max-cost-cents-per-gpu-hour", "1000")
        no_price = {k: v for k, v in B300_IB.items() if k != "costPerHourCents"}
        self.assertFalse(hg.matches(no_price, a))
        for bad in (float("nan"), float("inf"), -1, "900", None, True):
            self.assertFalse(hg.matches({**B300_IB, "costPerHourCents": bad}, a), bad)

    def test_non_finite_or_negative_caps_rejected_at_parse(self):
        for flag in ("--max-cost-cents-per-hour", "--max-cost-cents-per-gpu-hour"):
            for bad in ("nan", "NaN", "inf", "-inf", "-1", "abc"):
                with self.assertRaises(SystemExit, msg=f"{flag} {bad}"), mock.patch("sys.stderr", io.StringIO()):
                    hg.parse_args(["grab", "--name", "fx", flag, bad])

    def test_bare_metal_gpu_count_multiple_of_8(self):
        with self.assertRaises(SystemExit), mock.patch("sys.stderr", io.StringIO()):
            hg.parse_args(["grab", "--name", "fx", "--gpu-count", "12"])

    # ---- request built from the matched option
    def test_grab_rents_once_with_label_and_ib(self):
        Fake.state["options"] = [B300_IB]
        out = self.grab("--ssh-key-id", "7")
        c = Fake.state["creates"]
        self.assertEqual(len(c), 1)
        self.assertEqual((c[0]["label"], c[0]["networkType"], c[0]["gpuCount"], c[0]["gpuType"], c[0]["rentalType"],
                          c[0]["region"], c[0]["sshPublicKeyIds"]),
                         ("fx-001", "infiniband", 16, "b300", "bare-metal", "us-central-1", [7]))
        self.assertTrue(all(h == "Bearer " + KEY for h in Fake.state["auth"]))
        self.assertEqual(self.outcomes(out), ["rented", "ready"])

    def test_bare_metal_rocev2_requests_ethernet(self):
        Fake.state["options"] = [{**B300_IB, "connectionType": "ethernet", "ethernetVariant": "rocev2"}]
        self.grab()
        self.assertEqual((Fake.state["creates"][0]["networkType"], Fake.state["creates"][0]["rentalType"]),
                         ("ethernet", "bare-metal"))

    def test_vm_rocev2_option(self):
        Fake.state["options"] = [{**B300_IB, "machineType": "virtual-machine", "connectionType": "ethernet",
                                  "ethernetVariant": "rocev2", "region": "us-southeast-4"}]
        self.grab()
        c = Fake.state["creates"][0]
        self.assertEqual((c["rentalType"], c["networkType"], c["region"]), ("virtual-machine", "ethernet", "us-southeast-4"))

    def test_dry_run_never_posts(self):
        Fake.state["options"] = [B300_IB]
        self.grab("--dry-run")
        self.assertNotIn("creates", Fake.state)

    def test_terminated_rental_is_not_ready(self):
        Fake.state["options"] = [B300_IB]
        Fake.state["create_mode"] = "terminated"
        out = self.grab()
        self.assertEqual(self.outcomes(out), ["rented", "terminated"])

    # ---- duplicate guards
    def test_existing_rental_stops_before_any_create(self):
        Fake.state["options"] = [B300_IB]
        Fake.state["rentals"] = [{"rentalId": "old", "label": "fx-001"}]
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit) as cm:
            hg.cmd_grab(self.args())
        self.assertEqual(cm.exception.code, 4)
        self.assertNotIn("creates", Fake.state)
        self.assertEqual(self.outcomes(out.getvalue()), ["duplicate"])

    def test_overlapping_run_rental_seen_before_post(self):
        """Another run's fx-002 appears after this run's startup check: the pre-POST check must stop it."""
        Fake.state["options"] = [B300_IB]
        Fake.state["on_options"] = lambda s: s.__setitem__("rentals", [{"rentalId": "other", "label": "fx-002"}])
        with redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as cm:
            hg.cmd_grab(self.args())
        self.assertEqual(cm.exception.code, 4)
        self.assertNotIn("creates", Fake.state)

    def test_unresolved_attempt_is_reconciled_before_polling(self):
        hg.record_attempt(self.state_dir, "fx", "fx-001", {"x": 1})
        Fake.state["options"] = [B300_IB]
        Fake.state["rentals"] = [{"rentalId": "earlier", "label": "fx-001", "startedAt": "t",
                                  "sshEndpoints": [{"host": "h", "port": 22, "user": "u"}]}]
        out = self.grab()                              # adopts, no POST
        self.assertNotIn("creates", Fake.state)
        self.assertEqual(self.outcomes(out), ["adopted", "ready"])
        Fake.state["rentals"] = []
        hg.mark_attempt(self.state_dir, "fx", resolved=False)
        with redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as cm:   # never appeared: stop, no POST
            hg.cmd_grab(self.args())
        self.assertEqual(cm.exception.code, 3)
        self.assertNotIn("creates", Fake.state)

    def test_other_runs_unresolved_attempt_blocks_post(self):
        """Review: run 2 passed startup; run 1 recorded an attempt (label fx-007) and was interrupted before marking
        it; the rental is not listed yet. Run 2 must reconcile fx-007, never overwrite the record or POST."""
        Fake.state["options"] = [B300_IB]
        Fake.state["on_options"] = lambda s: hg.read_attempt(self.state_dir, "fx") or \
            hg.record_attempt(self.state_dir, "fx", "fx-007", {"label": "fx-007"})
        with redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit) as cm:
            hg.cmd_grab(self.args())
        self.assertEqual(cm.exception.code, 3)
        self.assertNotIn("creates", Fake.state)
        self.assertEqual(hg.read_attempt(self.state_dir, "fx")["label"], "fx-007")
        self.assertEqual(self.outcomes(out.getvalue()), ["unknown"])

    def test_other_runs_unresolved_attempt_adopted_when_it_appears(self):
        Fake.state["options"] = [B300_IB]
        r7 = {"rentalId": "r7", "label": "fx-007", "startedAt": "t", "sshEndpoints": [{"host": "h", "port": 22}]}

        def hook(s):
            if not hg.read_attempt(self.state_dir, "fx"):
                hg.record_attempt(self.state_dir, "fx", "fx-007", {"label": "fx-007"})
            else:
                s["rentals"] = [r7]
        Fake.state["on_options"] = hook
        calls = {"n": 0}
        real = hg.list_active_rentals

        def lagging():   # the pre-POST prefix check runs before fx-007 is listed; the lookup then finds it
            calls["n"] += 1
            if calls["n"] == 2:
                Fake.state["rentals"] = [r7]
            return real()
        with mock.patch("hyperbolic_grab.list_active_rentals", lagging):
            out = self.grab()
        self.assertNotIn("creates", Fake.state)
        self.assertEqual(self.outcomes(out), ["adopted", "ready"])

    def test_successful_attempt_blocks_while_active_list_lags(self):
        """Review: after a successful create the active list may not show the rental yet; no second create."""
        Fake.state["options"] = [B300_IB]
        self.grab()
        self.assertEqual(len(Fake.state["creates"]), 1)
        Fake.state["rentals"] = []                       # provider list lags
        with redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit) as cm:
            hg.cmd_grab(self.args("--name-start", "2"))
        self.assertEqual((cm.exception.code, len(Fake.state["creates"])), (4, 1))
        self.assertEqual(self.outcomes(out.getvalue()), ["duplicate"])

    def test_successful_attempt_by_other_run_during_polling_blocks(self):
        Fake.state["options"] = [B300_IB]

        def hook(s):
            if not hg.read_attempt(self.state_dir, "fx"):
                hg.record_attempt(self.state_dir, "fx", "fx-009", {})
                hg.mark_attempt(self.state_dir, "fx", resolved=True, rentalId="r9")
        Fake.state["on_options"] = hook
        with redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as cm:
            hg.cmd_grab(self.args())
        self.assertEqual(cm.exception.code, 4)
        self.assertNotIn("creates", Fake.state)

    def test_default_state_dir_and_unwritable_dir(self):
        with mock.patch.dict(os.environ, {"HYPERBOLIC_GRAB_STATE_DIR": "", "XDG_STATE_HOME": "", "STATE_DIRECTORY": ""}), \
                mock.patch("hyperbolic_grab.os.geteuid", lambda: 1000):
            a = hg.parse_args(["grab", "--name", "fx"])
            self.assertEqual(a.state_dir, os.path.expanduser("~/.local/state/hyperbolic-grab"))
        with mock.patch("hyperbolic_grab.os.geteuid", lambda: 0), mock.patch.dict(os.environ,
                                                                                    {"HYPERBOLIC_GRAB_STATE_DIR": "", "STATE_DIRECTORY": ""}):
            self.assertEqual(hg.parse_args(["grab", "--name", "fx"]).state_dir, "/var/lib/hyperbolic-grab")
        with mock.patch.dict(os.environ, {"HYPERBOLIC_GRAB_STATE_DIR": "", "STATE_DIRECTORY": "/var/lib/hg:/other"}), \
                mock.patch("hyperbolic_grab.os.geteuid", lambda: 1000):
            self.assertEqual(hg.parse_args(["grab", "--name", "fx"]).state_dir, "/var/lib/hg")
        with mock.patch.dict(os.environ, {"HYPERBOLIC_GRAB_STATE_DIR": "/x/y"}):
            self.assertEqual(hg.parse_args(["grab", "--name", "fx"]).state_dir, "/x/y")
        ro = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, ro, True)
        os.chmod(ro, 0o500)
        self.addCleanup(os.chmod, ro, 0o700)
        if os.geteuid() != 0:
            with self.assertRaises(SystemExit) as cm:
                hg.PrefixLock(os.path.join(ro, "sub"), "fx")
            self.assertIn("--state-dir", str(cm.exception))

    def test_invalid_active_envelope_stops_before_create(self):
        Fake.state["options"] = [B300_IB]
        Fake.state["bad_envelope"] = True
        with redirect_stdout(io.StringIO()), self.assertRaises(hg.BadReply):
            hg.cmd_grab(self.args())
        self.assertNotIn("creates", Fake.state)

    # ---- create outcomes
    def test_refusal_keeps_polling_then_rents(self):
        Fake.state["options"] = [B300_IB]
        Fake.state["create_mode"] = "refuse"
        real = hg.create_rental
        calls = {"n": 0}

        def flip(body):
            calls["n"] += 1
            if calls["n"] == 2:
                Fake.state["create_mode"] = "ok"
            return real(body)
        with mock.patch("hyperbolic_grab.create_rental", flip):
            self.grab()
        self.assertEqual(len(Fake.state["creates"]), 2)
        self.assertEqual(len(Fake.state["rentals"]), 1)

    def test_accept_then_500_adopts_and_never_reposts(self):
        Fake.state["options"] = [B300_IB]
        Fake.state["create_mode"] = "accept-then-500"
        self.grab()
        self.assertEqual(len(Fake.state["creates"]), 1)

    def test_accept_then_drop_adopts_and_never_reposts(self):
        Fake.state["options"] = [B300_IB]
        Fake.state["create_mode"] = "accept-then-drop"
        self.grab()
        self.assertEqual(len(Fake.state["creates"]), 1)

    def test_redirect_on_create_is_unknown_not_refusal(self):
        Fake.state["options"] = [B300_IB]
        Fake.state["create_mode"] = "accept-then-303"
        self.grab()
        self.assertEqual(len(Fake.state["creates"]), 1)

    def test_unknown_outcome_not_found_stops_exit_3(self):
        Fake.state["options"] = [B300_IB]
        Fake.state["create_mode"] = "500-not-created"
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit) as cm:
            hg.cmd_grab(self.args())
        self.assertEqual(cm.exception.code, 3)
        self.assertEqual(len(Fake.state["creates"]), 1)
        self.assertEqual(self.outcomes(out.getvalue()), ["unknown"])

    def test_null_list_or_idless_success_reply_reconciles_never_reposts(self):
        for reply in (None, [], [{"rentalId": "x"}], {}, {"rentalId": ""}, {"rentalId": 5}):
            self.state_dir = tempfile.mkdtemp()
            self.addCleanup(shutil.rmtree, self.state_dir, True)
            Fake.state = {"options": [B300_IB], "rentals": []}
            posts = []
            with mock.patch("hyperbolic_grab.create_rental", lambda body: posts.append(body) or reply), \
                    redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as cm:
                hg.cmd_grab(self.args())
            self.assertEqual((len(posts), cm.exception.code), (1, 3), reply)

    def test_no_match_never_posts(self):
        Fake.state["options"] = [{**B300_IB, "gpuType": "h100"}]
        n = {"i": 0}
        real = hg.list_options

        def bounded():
            n["i"] += 1
            if n["i"] > 3:
                raise KeyboardInterrupt
            return real()
        with mock.patch("hyperbolic_grab.list_options", bounded), redirect_stdout(io.StringIO()):
            with self.assertRaises(KeyboardInterrupt):
                hg.cmd_grab(self.args())
        self.assertNotIn("creates", Fake.state)

    # ---- key handling
    def test_api_key_never_printed_on_success_or_error(self):
        Fake.state["options"] = [B300_IB]
        Fake.state["create_mode"] = "echo-auth"
        out = io.StringIO()
        n = {"i": 0}
        real = hg.list_options

        def bounded():
            n["i"] += 1
            if n["i"] > 2:
                raise KeyboardInterrupt
            return real()
        with redirect_stdout(out), mock.patch("hyperbolic_grab.list_options", bounded):
            with self.assertRaises(KeyboardInterrupt):
                hg.cmd_grab(self.args())
        self.assertIn("create refused", out.getvalue())
        self.assertNotIn(KEY, out.getvalue())

    def test_malformed_key_rejected_without_echo(self):
        for bad in ("two\nlines-0123456789abcdef", "short", "has space 0123456789abcdef"):
            with mock.patch.dict(os.environ, {"HYPERBOLIC_API_KEY": bad}), self.assertRaises(SystemExit) as cm:
                hg.load_api_key(None)
            self.assertNotIn(bad.strip(), str(cm.exception))


if __name__ == "__main__":
    unittest.main()
