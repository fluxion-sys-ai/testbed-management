#!/usr/bin/env python3
"""
hyperbolic_grab.py — poll Hyperbolic on-demand GPU capacity and rent when a matching option appears.

Modelled on lambda_grab.py (same safety rules). Hyperbolic API v2: https://hyperbolic.ai/docs/api-reference
    GET  /v2/on-demand/rental-options      options with gpuType, gpuCount, machineType, connectionType,
                                           ethernetVariant, totalAvailable, nodes[], region, costPerHourCents
    POST /v2/on-demand/rentals             rentalType, gpuCount, gpuType, networkType, region, label, sshPublicKeyIds
    GET  /v2/on-demand/rentals/active      page of rentals (items[]): rentalId, label, nodes, networkInterfaces,
                                           sshEndpoints, startedAt, terminatedAt
    POST /v2/on-demand/rentals/terminate   {"rentalId": ...}
    POST /v2/ssh-keys                      {"name": ..., "publicKey": ...} -> {"id": ...}

Usage:
    hyperbolic_grab.py options [--gpu-type b300]                 # what is offered now (read-only)
    hyperbolic_grab.py rentals                                   # active rentals (read-only)
    hyperbolic_grab.py add-ssh-key --name N --public-key-file F  # register a public key, print its id
    hyperbolic_grab.py grab --gpu-type b300 --gpu-count 16 --rdma --name fluxion-b300 [--rental-type bare-metal]
                       [--region R] [--ssh-key-id ID ...] [--poll-interval 5] [--max-cost-cents-per-hour N]
                       [--max-cost-cents-per-gpu-hour N] [--dry-run]

Safety (lessons from lambda_grab.py):
  - One rental at most per run, named <name>-NNN (the label is the idempotency key: the API has none).
  - Before renting, active rentals are reconciled by label; an existing <name>-* rental stops the run (no second one).
  - A create that fails with a 4xx is a refusal (no capacity, bad input): keep polling. Anything else (5xx, timeout,
    dropped connection, unreadable reply) is an UNKNOWN outcome: never POST again; look the label up for 10 min, adopt
    it if it appears, otherwise stop (exit 3) for a human to check the console.
  - Fixed poll cadence (request time included). The API key is read from HYPERBOLIC_API_KEY or --api-key-file and
    never printed.

Notifications: SLACK_WEBHOOK_URL (optional) gets a message when a rental is created, adopted or stopped.
"""

import argparse
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime

BASE_URL = os.environ.get("HYPERBOLIC_BASE_URL", "https://api.hyperbolic.ai")
RECONCILE_SECONDS = 600
UA = "fluxion-hyperbolic-grab/1.0"
_KEY = {"value": None}


class ApiHTTPError(RuntimeError):
    """The API answered with an HTTP error status: the request was received and refused."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def _ts() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log(msg: str) -> None:
    print(f"[{_ts()}] {msg}", flush=True)


def load_api_key(path: str | None) -> str:
    key = os.environ.get("HYPERBOLIC_API_KEY", "").strip()
    if not key and path:
        with open(path) as f:
            key = f.read().strip()
    if not key:
        sys.exit("ERROR: no API key (set HYPERBOLIC_API_KEY or pass --api-key-file).")
    return key


def _request(method: str, path: str, body: dict | None = None, auth: bool = True, timeout: float = 30):
    headers = {"User-Agent": UA, "Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if auth:
        headers["Authorization"] = "Bearer " + _KEY["value"]
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE_URL + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        text = exc.read().decode(errors="replace")[:500]
        raise ApiHTTPError(exc.code, f"HTTP {exc.code} {method} {path}: {text}") from exc


def list_options() -> list[dict]:
    d = _request("GET", "/v2/on-demand/rental-options")
    return d if isinstance(d, list) else d.get("items", d.get("data", []))


def list_active_rentals() -> list[dict]:
    out, page = [], 1
    while True:
        d = _request("GET", f"/v2/on-demand/rentals/active?page={page}&pageSize=100")
        items = d.get("items", []) if isinstance(d, dict) else d
        out.extend(items)
        if not isinstance(d, dict) or page >= int(d.get("totalPages") or 1):
            return out
        page += 1


def create_rental(body: dict) -> dict:
    return _request("POST", "/v2/on-demand/rentals", body)


def notify(message: str) -> None:
    log("NOTIFY: " + message)
    hook = os.environ.get("SLACK_WEBHOOK_URL", "").strip()
    if hook:
        try:
            req = urllib.request.Request(hook, data=json.dumps({"text": message}).encode(),
                                         headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(req, timeout=10)
        except Exception as exc:  # noqa: BLE001
            log(f"Slack notification failed: {exc}")


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------

def valid_cost(opt: dict):
    """costPerHourCents as a finite number >= 0, or None."""
    c = opt.get("costPerHourCents")
    if isinstance(c, bool) or not isinstance(c, (int, float)):
        return None
    c = float(c)
    return c if math.isfinite(c) and c >= 0 else None


def is_rdma(opt: dict) -> bool:
    return opt.get("connectionType") == "infiniband" or opt.get("ethernetVariant") == "rocev2"


def option_gpus(opt: dict) -> int:
    nodes = opt.get("nodes") or []
    per_nodes = sum(int(n.get("gpuCount") or 0) for n in nodes)
    return max(int(opt.get("gpuCount") or 0), per_nodes)


def matches(opt: dict, a) -> bool:
    if not opt.get("enabled", True):
        return False
    if opt.get("gpuType") != a.gpu_type:
        return False
    if a.rental_type and opt.get("machineType") != a.rental_type:
        return False
    if a.region and opt.get("region") != a.region:
        return False
    if a.rdma and not is_rdma(opt):
        return False
    if a.max_cost_cents_per_hour is not None or a.max_cost_cents_per_gpu_hour is not None:
        cost = valid_cost(opt)
        if cost is None:            # absent, non-numeric, non-finite or negative price: never spend on it
            return False
        if a.max_cost_cents_per_hour is not None and cost > a.max_cost_cents_per_hour:
            return False
        if a.max_cost_cents_per_gpu_hour is not None:
            g = opt.get("gpuCount")
            if not isinstance(g, int) or isinstance(g, bool) or g <= 0 or cost / g > a.max_cost_cents_per_gpu_hour:
                return False
    if a.spot_ok is False and opt.get("spotOnly"):
        return False
    # Capacity: the option must offer at least the requested GPUs now. totalAvailable is the quantity the API says is
    # free; nodes[] describes the machine shape. Both must cover the request.
    avail = int(opt.get("totalAvailable") or 0)
    return avail >= a.gpu_count and (a.gpu_count <= option_gpus(opt) or a.allow_multi_option)


def describe(opt: dict) -> str:
    nodes = opt.get("nodes") or []
    return (f"{opt.get('machineType')} {opt.get('region')} {opt.get('gpuType')} x{opt.get('gpuCount')} "
            f"nodes={len(nodes)}({','.join(str(n.get('gpuCount')) for n in nodes)}) "
            f"net={opt.get('connectionType')}/{opt.get('ethernetVariant') or '-'} avail={opt.get('totalAvailable')} "
            f"${float(opt.get('costPerHourCents') or 0) / 100:.2f}/h enabled={opt.get('enabled')} spotOnly={opt.get('spotOnly')}")


# ---------------------------------------------------------------------------
# Rentals
# ---------------------------------------------------------------------------

def label_of(r: dict) -> str:
    return r.get("label") or r.get("name") or ""


def ours(rentals: list[dict], name: str) -> list[dict]:
    return [r for r in rentals if label_of(r).startswith(name + "-") and not r.get("terminatedAt")]


def resolve_unknown(label: str, why) -> dict:
    log(f"create of {label}: outcome unknown ({why}); not sending it again; looking it up by label")
    deadline = time.time() + RECONCILE_SECONDS
    while True:
        try:
            hit = [r for r in list_active_rentals() if label_of(r) == label]
            if hit:
                log(f"{label} exists ({hit[0].get('rentalId')}): adopting it")
                return hit[0]
        except Exception as exc:  # noqa: BLE001
            log(f"lookup of {label} failed (will retry): {exc}")
        if time.time() >= deadline:
            break
        time.sleep(15)
    notify(f"Hyperbolic: create of {label} has an unknown outcome ({why}) and it never appeared in active rentals. "
           f"Stopped without retrying: check the Hyperbolic console.")
    sys.exit(3)


def wait_ready(rental_id: str, poll: float = 15, timeout: float = 3600) -> dict:
    """Wait for startedAt and SSH endpoints. Only polls; never creates again."""
    deadline = time.time() + timeout
    last = {}
    while time.time() < deadline:
        try:
            for r in list_active_rentals():
                if r.get("rentalId") == rental_id:
                    last = r
                    if r.get("terminatedAt"):
                        return r
                    if r.get("startedAt") and r.get("sshEndpoints"):
                        return r
        except Exception as exc:  # noqa: BLE001
            log(f"status check failed (will retry, no new create): {exc}")
        time.sleep(poll)
    log(f"{rental_id} not ready after {timeout:.0f} s; returning its last state")
    return last


def summarize(r: dict) -> str:
    eps = ", ".join(f"{e.get('user')}@{e.get('host')}:{e.get('port')}" for e in r.get("sshEndpoints") or [])
    priv = ", ".join(str(n.get("privateIp")) for n in r.get("networkInterfaces") or [])
    return (f"{r.get('rentalId')} label={label_of(r)} {r.get('rentalType')} {r.get('region')} {r.get('gpuType')} "
            f"x{r.get('gpuCount')} net={r.get('connectionType')}/{r.get('ethernetVariant') or '-'} "
            f"ssh=[{eps}] private=[{priv}] started={r.get('startedAt')} terminated={r.get('terminatedAt')}")


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def cmd_options(a) -> None:
    opts = list_options()
    shown = [o for o in opts if not a.gpu_type or o.get("gpuType") == a.gpu_type]
    for o in sorted(shown, key=lambda o: (str(o.get("gpuType")), str(o.get("region")))):
        print(describe(o))
    print(f"{len(shown)} of {len(opts)} options shown")


def cmd_rentals(a) -> None:
    rs = list_active_rentals()
    for r in rs:
        print(summarize(r))
    print(f"{len(rs)} active rentals")


def cmd_add_ssh_key(a) -> None:
    with open(a.public_key_file) as f:
        pub = f.read().strip()
    d = _request("POST", "/v2/ssh-keys", {"name": a.name, "publicKey": pub})
    print(f"ssh key id {d.get('id')} name {d.get('name', a.name)}")


def cmd_grab(a) -> None:
    label = f"{a.name}-{a.name_start:03d}"
    existing = ours(list_active_rentals(), a.name)
    if existing:
        notify(f"Hyperbolic: an active rental named {a.name}-* already exists ({summarize(existing[0])}); not renting "
               f"another. Terminate it or use a different --name.")
        sys.exit(4)
    body = {"rentalType": a.rental_type or "bare-metal", "gpuCount": a.gpu_count, "gpuType": a.gpu_type,
            "label": label, "termType": "on-demand"}
    if body["rentalType"] == "bare-metal":
        body["networkType"] = "infiniband"
    if a.ssh_key_id:
        body["sshPublicKeyIds"] = a.ssh_key_id
    log(f"polling every {a.poll_interval:.1f} s for {a.gpu_type} x{a.gpu_count} "
        f"({body['rentalType']}{', RDMA' if a.rdma else ''}{', ' + a.region if a.region else ''}) as {label}"
        f"{' [dry-run]' if a.dry_run else ''}")
    n = 0
    while True:
        t0 = time.time()
        n += 1
        best = None
        try:
            opts = list_options()
            cand = [o for o in opts if matches(o, a)]
            if n == 1 or n % max(1, int(300 / a.poll_interval)) == 0:
                log(f"poll {n}: {len(opts)} options, {len(cand)} match")
            if cand:
                best = min(cand, key=lambda o: valid_cost(o) if valid_cost(o) is not None else float("inf"))
        except Exception as exc:  # noqa: BLE001  quote polling only: nothing has been sent yet
            log(f"poll {n} failed (will retry): {exc}")
        if best is not None:
            body["region"] = best.get("region")
            if best.get("machineType") == "virtual-machine":
                body["rentalType"] = "virtual-machine"
                body.pop("networkType", None)
            else:
                body["rentalType"] = "bare-metal"
                body["networkType"] = "infiniband"
            log(f"match: {describe(best)}")
            if a.dry_run:
                log(f"[dry-run] would POST /v2/on-demand/rentals {json.dumps(body)}")
                return
            r = rent_once(body, label)          # returns a rental dict, None on a definite refusal, or exits
            if r is not None:
                rid = r.get("rentalId")
                notify(f"Hyperbolic: rented {label} ({rid}): {describe(best)}. Waiting for it to start.")
                ready = wait_ready(rid)
                notify(f"Hyperbolic: {summarize(ready)}")
                return
        time.sleep(max(0.0, a.poll_interval - (time.time() - t0)))


def rent_once(body: dict, label: str):
    """POST once. A 4xx is a refusal (None: keep polling). Anything else that is not a dict with a rentalId (5xx,
    timeout, dropped connection, unparseable JSON, null, a list, an object without rentalId) is an unknown outcome:
    never POST again; reconcile by label (adopt or exit 3)."""
    try:
        r = create_rental(body)
    except ApiHTTPError as exc:
        if 400 <= exc.code < 500:
            log(f"create refused ({exc}); keep polling")
            return None
        return resolve_unknown(label, exc)
    except Exception as exc:  # noqa: BLE001
        return resolve_unknown(label, exc)
    if not isinstance(r, dict) or not isinstance(r.get("rentalId"), str) or not r.get("rentalId"):
        return resolve_unknown(label, f"unusable success reply ({type(r).__name__})")
    return r


def _cap(text: str) -> float:
    """A spend cap: a finite number >= 0 (rejects nan, inf, negatives) before any API call."""
    try:
        v = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}")
    if not math.isfinite(v) or v < 0:
        raise argparse.ArgumentTypeError(f"must be a finite number >= 0, got {text!r}")
    return v


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--api-key-file", default=os.environ.get("HYPERBOLIC_API_KEY_FILE"))
    sub = p.add_subparsers(dest="cmd", required=True)
    o = sub.add_parser("options")
    o.add_argument("--gpu-type")
    sub.add_parser("rentals")
    k = sub.add_parser("add-ssh-key")
    k.add_argument("--name", required=True)
    k.add_argument("--public-key-file", required=True)
    g = sub.add_parser("grab")
    g.add_argument("--gpu-type", default="b300")
    g.add_argument("--gpu-count", type=int, default=16, help="total GPUs (bare metal: a multiple of 8)")
    g.add_argument("--rental-type", choices=["bare-metal", "virtual-machine"], default=None,
                   help="restrict to one machine type (default: either)")
    g.add_argument("--rdma", action="store_true", help="require InfiniBand or RoCEv2")
    g.add_argument("--region")
    g.add_argument("--name", required=True, help="label prefix; the rental is <name>-NNN")
    g.add_argument("--name-start", type=int, default=1)
    g.add_argument("--ssh-key-id", type=int, action="append")
    g.add_argument("--poll-interval", type=float, default=5.0)
    g.add_argument("--max-cost-cents-per-hour", type=_cap, help="cap on the whole option's costPerHourCents")
    g.add_argument("--max-cost-cents-per-gpu-hour", type=_cap, help="cap on costPerHourCents / gpuCount")
    g.add_argument("--allow-multi-option", action="store_true",
                   help="accept an option whose single shape is smaller than --gpu-count if totalAvailable covers it")
    g.add_argument("--spot-ok", action="store_true", default=False)
    g.add_argument("--dry-run", action="store_true")
    a = p.parse_args(argv)
    if a.cmd == "grab" and a.gpu_count % 8 and (a.rental_type or "bare-metal") == "bare-metal":
        p.error("--gpu-count must be a multiple of 8 for bare metal")
    return a


def main(argv=None) -> None:
    a = parse_args(argv)
    if a.cmd != "options":
        _KEY["value"] = load_api_key(a.api_key_file)
    else:
        try:
            _KEY["value"] = load_api_key(a.api_key_file)
        except SystemExit:
            _KEY["value"] = ""
    {"options": cmd_options, "rentals": cmd_rentals, "add-ssh-key": cmd_add_ssh_key, "grab": cmd_grab}[a.cmd](a)


if __name__ == "__main__":
    main()
