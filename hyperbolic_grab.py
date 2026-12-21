#!/usr/bin/env python3
"""
hyperbolic_grab.py — poll Hyperbolic on-demand GPU capacity and rent when a matching option appears.

Modelled on lambda_grab.py (same safety rules). Hyperbolic API v2: https://hyperbolic.ai/docs/api-reference
    GET  /v2/on-demand/rental-options      options; live data (12-21): each option is a whole cluster size
                                           (gpuCount = total GPUs, nodes[] = one node's shape, totalAvailable = the
                                           region's free GPUs, costPerHourCents = the whole option per hour)
    POST /v2/on-demand/rentals             rentalType, gpuCount, gpuType, networkType, region, label, sshPublicKeyIds
    GET  /v2/on-demand/rentals/active      {items[], total, page, pageSize, totalPages}
    POST /v2/on-demand/rentals/terminate   {"rentalId": ...}
    GET|POST /v2/ssh-keys                  {"name": ..., "publicKey": ...} -> {"id": ...}

Usage:
    hyperbolic_grab.py options [--gpu-type b300]                 # what is offered now (read-only)
    hyperbolic_grab.py rentals                                   # active rentals (read-only)
    hyperbolic_grab.py add-ssh-key --name N --public-key-file F  # register a public key, print its id
    hyperbolic_grab.py grab --gpu-type b300 --gpu-count 16 --rdma --name fluxion-b300 [--rental-type bare-metal]
                       [--region R] [--ssh-key-id ID ...] [--poll-interval 5] [--max-cost-cents-per-hour N]
                       [--max-cost-cents-per-gpu-hour N] [--state-dir D] [--dry-run]

Safety (lessons from lambda_grab.py and review):
  - One rental at most per name prefix: a per-prefix lock (flock in --state-dir) is held from the final checks through
    the POST, and those checks run again right before every POST, so overlapping runs on one host cannot both rent.
    The checks are (1) the attempt record and (2) the active rentals named <name>-*.
  - Each POST is recorded in --state-dir/<name>.attempt before it is sent. Before every POST (and at startup) the
    record decides: an unresolved attempt (from this or another run) is reconciled by its own label (adopt, or stop
    for a human) and never overwritten; a successful attempt blocks every later create under that prefix until a human
    removes the record (after terminating the rental), even while the provider's active list does not show it yet;
    only a refused attempt (4xx) lets the next POST go ahead. The label <name>-NNN is the idempotency key.
  - --state-dir defaults to $HYPERBOLIC_GRAB_STATE_DIR, else systemd's $STATE_DIRECTORY (StateDirectory=), else
    /var/lib/hyperbolic-grab for root, else ~/.local/state/hyperbolic-grab. Runs that share a prefix must share it.
  - A create that fails with a 4xx is a refusal (no capacity, bad input): keep polling. Anything else (3xx: redirects
    are never followed on create, 5xx, timeout, dropped connection, a reply that is not an object with a string
    rentalId) is an UNKNOWN outcome: never POST again; look the label up for 10 min, adopt it if it appears, otherwise
    stop (exit 3) for a human.
  - An active-rentals reply that is not the documented page envelope stops the run before any create.
  - Caps apply to the total price of the GPUs requested, read from an option of exactly that size (the create request
    cannot select smaller units, so under a cap a smaller option never matches); an option whose price cannot be
    determined never matches.
  - The create request carries the matched option's region, machine type and network type.
  - The API key comes from HYPERBOLIC_API_KEY or --api-key-file, must be one printable token, and never appears in
    output: every error message is redacted and response bodies are cut before they are logged or notified.

Notifications: SLACK_WEBHOOK_URL (optional) gets a message when a rental is created, adopted or stopped.
"""

import argparse
import errno
import fcntl
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime

BASE_URL = os.environ.get("HYPERBOLIC_BASE_URL", "https://api.hyperbolic.ai")
RECONCILE_SECONDS = 600
UA = "fluxion-hyperbolic-grab/1.0"
_KEY = {"value": None}
_KEY_RE = re.compile(r"^[A-Za-z0-9._~+/=-]{16,512}$")


class ApiHTTPError(RuntimeError):
    """The API answered with an HTTP status: the request was received and answered."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


class BadReply(RuntimeError):
    """A reply that does not have the documented shape."""


def _ts() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def redact(text) -> str:
    s = str(text)
    k = _KEY["value"]
    if k:
        s = s.replace(k, "<redacted>")
    s = re.sub(r"(?i)(bearer\s+)[^\s\"',}]+", r"\1<redacted>", s)
    return s[:300]


def log(msg: str) -> None:
    print(f"[{_ts()}] {redact(msg) if _KEY['value'] else msg}", flush=True)


def load_api_key(path: str | None) -> str:
    key = os.environ.get("HYPERBOLIC_API_KEY", "").strip()
    if not key and path:
        with open(path) as f:
            key = f.read().strip()
    if not key:
        sys.exit("ERROR: no API key (set HYPERBOLIC_API_KEY or pass --api-key-file).")
    if not _KEY_RE.match(key):
        sys.exit("ERROR: the API key is not a single printable token (check the file; it is not shown).")
    return key


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None   # urllib then raises HTTPError(code): a 3xx on create is an unknown outcome


_OPEN_NOREDIRECT = urllib.request.build_opener(_NoRedirect)


def _request(method: str, path: str, body: dict | None = None, auth: bool = True, timeout: float = 30,
             follow_redirects: bool = True):
    headers = {"User-Agent": UA, "Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if auth:
        headers["Authorization"] = "Bearer " + _KEY["value"]
    data = json.dumps(body).encode() if body is not None else None
    try:
        req = urllib.request.Request(BASE_URL + path, data=data, headers=headers, method=method)
        opener = urllib.request.urlopen if follow_redirects else _OPEN_NOREDIRECT.open
        with opener(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        try:
            text = exc.read().decode(errors="replace")
        except Exception:  # noqa: BLE001
            text = ""
        raise ApiHTTPError(exc.code, redact(f"HTTP {exc.code} {method} {path}: {text[:200]}")) from None
    except Exception as exc:  # noqa: BLE001  transport errors: keep the class, never the raw text
        raise RuntimeError(redact(f"{type(exc).__name__} on {method} {path}: {exc}")) from None
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        raise BadReply(f"{method} {path}: reply is not JSON") from None


def list_options() -> list[dict]:
    d = _request("GET", "/v2/on-demand/rental-options")
    if not isinstance(d, list) or not all(isinstance(o, dict) for o in d):
        raise BadReply("rental-options reply is not a list of objects")
    return d


def list_active_rentals() -> list[dict]:
    """All active rentals. Raises BadReply unless every page is the documented envelope."""
    out, page = [], 1
    while True:
        d = _request("GET", f"/v2/on-demand/rentals/active?page={page}&pageSize=100")
        if not isinstance(d, dict) or not isinstance(d.get("items"), list) \
                or not isinstance(d.get("totalPages"), int) or isinstance(d.get("totalPages"), bool) \
                or not all(isinstance(r, dict) for r in d["items"]):
            raise BadReply("rentals/active reply is not {items: [...], totalPages: int}")
        out.extend(d["items"])
        if page >= d["totalPages"]:
            return out
        page += 1
        if page > 1000:
            raise BadReply("rentals/active paging did not end")


def create_rental(body: dict):
    return _request("POST", "/v2/on-demand/rentals", body, follow_redirects=False)


def outcome(kind: str, label: str, rental_id=None) -> None:
    """One machine-readable line per terminal event, for pagers: OUTCOME <kind> <rentalId|-> <label>.
    kinds: rented, adopted, ready, terminated, not-ready, duplicate, unknown."""
    print(f"OUTCOME {kind} {rental_id or '-'} {label}", flush=True)


def notify(message: str) -> None:
    message = redact(message) if _KEY["value"] else message
    log("NOTIFY: " + message)
    hook = os.environ.get("SLACK_WEBHOOK_URL", "").strip()
    if hook:
        try:
            req = urllib.request.Request(hook, data=json.dumps({"text": message}).encode(),
                                         headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(req, timeout=10)
        except Exception as exc:  # noqa: BLE001
            log(f"Slack notification failed: {type(exc).__name__}")


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------

def _num(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    v = float(v)
    return v if math.isfinite(v) and v >= 0 else None


def valid_cost(opt: dict):
    """costPerHourCents as a finite number >= 0, or None."""
    return _num(opt.get("costPerHourCents"))


def option_size(opt: dict):
    """The option's total GPUs as a positive int, or None."""
    g = opt.get("gpuCount")
    return g if isinstance(g, int) and not isinstance(g, bool) and g > 0 else None


def total_cost(opt: dict, gpu_count: int):
    """Price per hour of gpu_count GPUs from this option, or None if it cannot be determined. The option's price
    covers option_size GPUs; a request larger than one option must be a whole multiple of it."""
    c, g = valid_cost(opt), option_size(opt)
    if c is None or g is None or gpu_count % g:
        return None
    return c * (gpu_count // g)


def network_type(opt: dict):
    """The create request's networkType for this option, or None if the request cannot express it."""
    if opt.get("connectionType") == "infiniband":
        return "infiniband"
    if opt.get("connectionType") == "ethernet":
        return "ethernet"
    return None


def is_rdma(opt: dict) -> bool:
    return opt.get("connectionType") == "infiniband" or opt.get("ethernetVariant") == "rocev2"


def matches(opt: dict, a) -> bool:
    if opt.get("enabled") is not True:
        return False
    if opt.get("gpuType") != a.gpu_type:
        return False
    if opt.get("machineType") not in ("bare-metal", "virtual-machine"):
        return False
    if a.rental_type and opt.get("machineType") != a.rental_type:
        return False
    if a.region and opt.get("region") != a.region:
        return False
    if a.rdma and not is_rdma(opt):
        return False
    if network_type(opt) is None:
        return False
    if a.spot_ok is False and opt.get("spotOnly"):
        return False
    size = option_size(opt)
    if size is None:
        return False
    if size != a.gpu_count and not (a.allow_multi_option and size < a.gpu_count and a.gpu_count % size == 0):
        return False
    avail = _num(opt.get("totalAvailable"))
    if avail is None or avail < a.gpu_count:
        return False
    if a.max_cost_cents_per_hour is not None or a.max_cost_cents_per_gpu_hour is not None:
        if size != a.gpu_count:   # the create cannot pick smaller units, so their price says nothing about it
            return False
        tc = total_cost(opt, a.gpu_count)
        if tc is None:   # price unknown or not a whole number of options: never spend on it
            return False
        if a.max_cost_cents_per_hour is not None and tc > a.max_cost_cents_per_hour:
            return False
        if a.max_cost_cents_per_gpu_hour is not None and tc / a.gpu_count > a.max_cost_cents_per_gpu_hour:
            return False
    return True


def describe(opt: dict) -> str:
    nodes = opt.get("nodes") or []
    c = valid_cost(opt)
    return (f"{opt.get('machineType')} {opt.get('region')} {opt.get('gpuType')} x{opt.get('gpuCount')} "
            f"nodes={len(nodes)}({','.join(str(n.get('gpuCount')) for n in nodes if isinstance(n, dict))}) "
            f"net={opt.get('connectionType')}/{opt.get('ethernetVariant') or '-'} avail={opt.get('totalAvailable')} "
            f"{'$%.2f/h' % (c / 100) if c is not None else 'price?'} enabled={opt.get('enabled')} "
            f"spotOnly={opt.get('spotOnly')}")


# ---------------------------------------------------------------------------
# Rentals
# ---------------------------------------------------------------------------

def label_of(r: dict) -> str:
    return r.get("label") or r.get("name") or ""


def ours(rentals: list[dict], name: str) -> list[dict]:
    return [r for r in rentals if label_of(r).startswith(name + "-") and not r.get("terminatedAt")]


def resolve_unknown(label: str, why) -> dict:
    log(f"create of {label}: outcome unknown ({redact(why)}); not sending it again; looking it up by label")
    deadline = time.time() + RECONCILE_SECONDS
    while True:
        try:
            hit = [r for r in list_active_rentals() if label_of(r) == label]
            if hit:
                log(f"{label} exists ({hit[0].get('rentalId')}): adopting it")
                return hit[0]
        except Exception as exc:  # noqa: BLE001
            log(f"lookup of {label} failed (will retry): {redact(exc)}")
        if time.time() >= deadline:
            break
        time.sleep(15)
    notify(f"Hyperbolic: create of {label} has an unknown outcome ({redact(why)}) and it never appeared in active "
           f"rentals. Stopped without retrying: check the Hyperbolic console.")
    outcome("unknown", label)
    sys.exit(3)


def wait_ready(rental_id: str, poll: float = 15, timeout: float = 3600) -> dict:
    """Wait for startedAt and SSH endpoints. Only polls; never creates again."""
    deadline = time.time() + timeout
    last = {"rentalId": rental_id}
    while time.time() < deadline:
        try:
            for r in list_active_rentals():
                if r.get("rentalId") == rental_id:
                    last = r
                    if r.get("terminatedAt") or (r.get("startedAt") and r.get("sshEndpoints")):
                        return r
        except Exception as exc:  # noqa: BLE001
            log(f"status check failed (will retry, no new create): {redact(exc)}")
        time.sleep(poll)
    log(f"{rental_id} not ready after {timeout:.0f} s; returning its last state")
    return last


def finish(r: dict, label: str, how: str, detail: str) -> None:
    """After a rental exists (rented now, or adopted): notify, wait for it, and emit exactly one final outcome."""
    rid = r.get("rentalId")
    notify(f"Hyperbolic: {how} {label} ({rid}): {detail}. Waiting for it to start.")
    outcome(how, label, rid)
    ready = wait_ready(rid)
    if ready.get("terminatedAt"):
        notify(f"Hyperbolic: {label} ({rid}) TERMINATED before it was usable: {ready.get('terminationReason')}")
        outcome("terminated", label, rid)
    elif ready.get("startedAt") and ready.get("sshEndpoints"):
        notify(f"Hyperbolic: ready {summarize(ready)}")
        outcome("ready", label, rid)
    else:
        notify(f"Hyperbolic: {label} ({rid}) not ready after 60 min: {summarize(ready)}")
        outcome("not-ready", label, rid)


def summarize(r: dict) -> str:
    eps = ", ".join(f"{e.get('user')}@{e.get('host')}:{e.get('port')}" for e in r.get("sshEndpoints") or []
                    if isinstance(e, dict))
    priv = ", ".join(str(n.get("privateIp")) for n in r.get("networkInterfaces") or [] if isinstance(n, dict))
    return (f"{r.get('rentalId')} label={label_of(r)} {r.get('rentalType')} {r.get('region')} {r.get('gpuType')} "
            f"x{r.get('gpuCount')} net={r.get('connectionType')}/{r.get('ethernetVariant') or '-'} "
            f"ssh=[{eps}] private=[{priv}] started={r.get('startedAt')} terminated={r.get('terminatedAt')}")


# ---------------------------------------------------------------------------
# Per-prefix lock and attempt record
# ---------------------------------------------------------------------------

class PrefixLock:
    """flock on <state_dir>/<name>.lock: serializes check-then-create across runs on this host."""

    def __init__(self, state_dir: str, name: str):
        self.path = os.path.join(state_dir, f"{name}.lock")
        self.fd = None
        try:
            os.makedirs(state_dir, mode=0o700, exist_ok=True)
        except OSError as exc:
            sys.exit(f"ERROR: cannot create the state directory {state_dir} ({exc.strerror}). Pass --state-dir (or set "
                     f"HYPERBOLIC_GRAB_STATE_DIR) to a directory this user can write; every run that shares a --name "
                     f"must use the same one.")

    def __enter__(self):
        try:
            self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as exc:
            sys.exit(f"ERROR: cannot open {self.path} ({exc.strerror}). Pass --state-dir to a directory this user can "
                     f"write.")
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        try:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
        finally:
            os.close(self.fd)


def default_state_dir() -> str:
    env = os.environ.get("HYPERBOLIC_GRAB_STATE_DIR", "").strip()
    if env:
        return env
    sd = os.environ.get("STATE_DIRECTORY", "").strip().split(":")[0]   # systemd StateDirectory= (first entry)
    if sd:
        return sd
    if os.geteuid() == 0:
        return "/var/lib/hyperbolic-grab"
    base = os.environ.get("XDG_STATE_HOME", "").strip() or os.path.expanduser("~/.local/state")
    return os.path.join(base, "hyperbolic-grab")


def attempt_path(state_dir: str, name: str) -> str:
    return os.path.join(state_dir, f"{name}.attempt")


def record_attempt(state_dir: str, name: str, label: str, body: dict) -> None:
    p = attempt_path(state_dir, name)
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"label": label, "body": body, "at": _ts()}, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, p)


def read_attempt(state_dir: str, name: str):
    try:
        with open(attempt_path(state_dir, name)) as f:
            return json.load(f)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return None
        raise
    except ValueError:
        return {"label": None, "corrupt": True}


def mark_attempt(state_dir: str, name: str, **fields) -> None:
    cur = read_attempt(state_dir, name) or {}
    cur.update(fields)
    p = attempt_path(state_dir, name)
    with open(p + ".tmp", "w") as f:
        json.dump(cur, f)
    os.replace(p + ".tmp", p)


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
    if not isinstance(d, dict):
        raise BadReply("ssh-keys reply is not an object")
    print(f"ssh key id {d.get('id')} name {d.get('name', a.name)}")


def build_body(a, label: str, opt: dict) -> dict:
    body = {"rentalType": opt["machineType"], "gpuCount": a.gpu_count, "gpuType": a.gpu_type, "label": label,
            "termType": "on-demand", "region": opt.get("region"), "networkType": network_type(opt)}
    if a.ssh_key_id:
        body["sshPublicKeyIds"] = a.ssh_key_id
    return body


def check_attempt(a, label: str):
    """Call with the prefix lock held. Returns None when the record allows a new POST (none, or the last attempt was
    refused); returns the rental adopted from an unresolved attempt; exits when a successful attempt blocks or the
    record is unreadable. Never overwrites an unresolved record."""
    path = attempt_path(a.state_dir, a.name)
    att = read_attempt(a.state_dir, a.name)
    if att is None or (att.get("resolved") and att.get("refused")):
        return None
    if att.get("corrupt") or not att.get("label"):
        notify(f"Hyperbolic: unreadable attempt record {path}; stopped for a human (check the console, then remove "
               f"the file).")
        outcome("unknown", label)
        sys.exit(3)
    if not att.get("resolved"):
        r = resolve_unknown(att["label"], f"unresolved attempt from {att.get('at')}")   # adopts or exits 3
        mark_attempt(a.state_dir, a.name, resolved=True, rentalId=r.get("rentalId"))
        return {"rental": r, "label": att["label"]}
    rid = att.get("rentalId")
    notify(f"Hyperbolic: an earlier run already rented {att['label']} ({rid}); not renting another under "
           f"{a.name}-*. After that rental is terminated, remove {path} to rent again.")
    outcome("duplicate", att["label"], rid)
    sys.exit(4)


def cmd_grab(a) -> None:
    label = f"{a.name}-{a.name_start:03d}"
    with PrefixLock(a.state_dir, a.name):
        adopted = check_attempt(a, label)
        if adopted is None:
            existing = ours(list_active_rentals(), a.name)   # BadReply stops the run here
            if existing:
                notify(f"Hyperbolic: an active rental named {a.name}-* already exists ({summarize(existing[0])}); not "
                       f"renting another. Terminate it or use a different --name.")
                outcome("duplicate", label_of(existing[0]), existing[0].get("rentalId"))
                sys.exit(4)
    if adopted is not None:
        finish(adopted["rental"], adopted["label"], "adopted", "from an earlier run's unresolved create")
        return
    log(f"polling every {a.poll_interval:.1f} s for {a.gpu_type} x{a.gpu_count} "
        f"({a.rental_type or 'any machine type'}{', RDMA' if a.rdma else ''}{', ' + a.region if a.region else ''})"
        f" as {label}{' [dry-run]' if a.dry_run else ''}")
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
                best = min(cand, key=lambda o: total_cost(o, a.gpu_count)
                           if total_cost(o, a.gpu_count) is not None else float("inf"))
        except Exception as exc:  # noqa: BLE001  quote polling only: nothing has been sent yet
            log(f"poll {n} failed (will retry): {redact(exc)}")
        if best is not None:
            body = build_body(a, label, best)
            log(f"match: {describe(best)}")
            if a.dry_run:
                log(f"[dry-run] would POST /v2/on-demand/rentals {json.dumps(body)}")
                return
            res = rent_guarded(a, body, label)
            if res is not None:
                r, how, used = res
                finish(r, used, how, describe(best) if how == "rented" else "from another run's unresolved create")
                return
        time.sleep(max(0.0, a.poll_interval - (time.time() - t0)))


def rent_guarded(a, body: dict, label: str):
    """Under the prefix lock: re-check the attempt record and the active rentals, record the attempt, POST once.
    Returns (rental, "rented"|"adopted", label), None on a refusal or an unreadable pre-check (no POST), or exits."""
    with PrefixLock(a.state_dir, a.name):
        adopted = check_attempt(a, label)   # another run's unresolved or successful attempt: never POST over it
        if adopted is not None:
            return adopted["rental"], "adopted", adopted["label"]
        try:
            existing = ours(list_active_rentals(), a.name)
        except Exception as exc:  # noqa: BLE001  guard unreadable: never create blind
            log(f"pre-create check failed, not creating this round: {redact(exc)}")
            return None
        if existing:
            notify(f"Hyperbolic: {summarize(existing[0])} appeared while polling (another run?); not renting another.")
            outcome("duplicate", label_of(existing[0]), existing[0].get("rentalId"))
            sys.exit(4)
        record_attempt(a.state_dir, a.name, label, body)
        r = rent_once(body, label)
        if r is None:
            mark_attempt(a.state_dir, a.name, resolved=True, refused=True)
            return None
        mark_attempt(a.state_dir, a.name, resolved=True, rentalId=r.get("rentalId"))
        return r, "rented", label


def rent_once(body: dict, label: str):
    """POST once. A 4xx is a refusal (None: keep polling). Anything else that is not an object with a string
    rentalId (3xx, 5xx, timeout, dropped connection, unparseable JSON, null, a list, no rentalId) is an unknown
    outcome: never POST again; reconcile by label (adopt or exit 3)."""
    try:
        r = create_rental(body)
    except ApiHTTPError as exc:
        if 400 <= exc.code < 500:
            log(f"create refused ({redact(exc)}); keep polling")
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
    g.add_argument("--max-cost-cents-per-hour", type=_cap, help="cap on the total price of --gpu-count GPUs")
    g.add_argument("--max-cost-cents-per-gpu-hour", type=_cap, help="cap on that total / --gpu-count")
    g.add_argument("--allow-multi-option", action="store_true",
                   help="accept an option smaller than --gpu-count when --gpu-count is a whole multiple of it")
    g.add_argument("--spot-ok", action="store_true", default=False)
    g.add_argument("--state-dir", default=None,
                   help="per-prefix lock and attempt record (default: $HYPERBOLIC_GRAB_STATE_DIR, else systemd's "
                        "$STATE_DIRECTORY, else /var/lib/hyperbolic-grab for root, else "
                        "~/.local/state/hyperbolic-grab)")
    g.add_argument("--dry-run", action="store_true")
    a = p.parse_args(argv)
    if a.cmd == "grab":
        a.state_dir = a.state_dir or default_state_dir()
        if a.gpu_count <= 0 or (a.gpu_count % 8 and (a.rental_type or "bare-metal") == "bare-metal"):
            p.error("--gpu-count must be a positive multiple of 8 for bare metal")
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,60}$", a.name):
            p.error("--name: letters, digits, '_', '.', '-' only")
    return a


def main(argv=None) -> None:
    a = parse_args(argv)
    try:
        _KEY["value"] = load_api_key(a.api_key_file)
    except SystemExit:
        if a.cmd != "options":
            raise
        _KEY["value"] = ""
    {"options": cmd_options, "rentals": cmd_rentals, "add-ssh-key": cmd_add_ssh_key, "grab": cmd_grab}[a.cmd](a)


if __name__ == "__main__":
    main()
