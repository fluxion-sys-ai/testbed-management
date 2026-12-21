# testbed-management

Tools for managing GPU testbeds on Lambda Cloud.

## `lambda_grab.py`

Polls Lambda Cloud for GPU instance availability and auto-launches instances the moment capacity appears. Notifies you via Slack and/or email when instances are grabbed. For multi-instance jobs, prints private network setup instructions so nodes can communicate over Lambda's internal 10.x.x.x network.

### Requirements

- Python 3.10+
- No external dependencies (stdlib only)

### Setup

```bash
export LAMBDA_API_KEY="your_api_key"          # required
export SLACK_WEBHOOK_URL="https://hooks.slack.com/..."  # optional
```

Add these to `~/.bashrc` to persist across sessions.

### Usage

#### List available instance types

```bash
python lambda_grab.py list
```

Shows all instance types, GPU/vCPU/RAM specs, and which regions currently have capacity.

#### Grab instances

```bash
python lambda_grab.py grab \
    --instance-types gpu_8x_h100_sxm4 gpu_8x_a100 \
    --count 2 \
    --ssh-key my-key \
    --name my-experiment \
    [--extra-ssh-keys key2 key3] \
    [--ssh-key-path ~/.ssh/id_rsa] \
    [--region us-west-1] \
    [--region-only] \
    [--name-start 3] \
    [--poll-interval 30] \
    [--filesystems fs-abc123] \
    [--each] \
    [--dry-run]
```

- `--instance-types` — ordered preference list; the first type with available capacity wins
- `--count` — number of instances to launch
- `--ssh-key` — SSH key name registered in your Lambda Cloud account used for the launch request (Lambda only supports one key at launch)
- `--extra-ssh-keys` — additional key names to inject into each instance after launch (fetched from Lambda by name and appended to `authorized_keys`)
- `--ssh-key-path` — path to the private key file for `--ssh-key`, used when injecting extra keys (defaults to your SSH agent)
- `--region` — preferred region; falls back to any available region if not found
- `--region-only` — launch only in `--region`; capacity elsewhere is ignored (without it, the first instance can land in another region and the rest follow it)
- `--poll-interval` — seconds between the starts of API polls (request time included), fractional allowed (default: 30)
- `--name` — base name for launched instances (default: `exp-<timestamp>`)
- `--name-start N` — give each instance its own name `<name>-<NNN>`, numbered from N (e.g. `--name b200-us-east-1 --name-start 3` gives `b200-us-east-1-003`, `-004`); without it every instance gets the base name. With `--each`, names are per target: `<name>-<type>-<NNN>`, numbered per type, so a restart maps every existing name back to its target. (Between commits e6fe674 and 4edb9ea, `--each --name-start` used global names `<name>-<NNN>`; if such instances exist the tool stops with exit 4 and asks you to rename them first.)
- `--filesystems` — Lambda filesystem names to attach (optional)
- `--each` — treat every `--instance-types` entry as its own target and launch `--count` of **each** (instead of the first available). One `/instance-types` request per interval serves all targets, so polling stays within Lambda's 1 req/s limit (despite the nominal 1 req/s, use `--poll-interval 2`: 1 s and 1.5 s both hit Cloudflare 429 bans within about a minute; 429s trigger exponential backoff); launches run in background threads so polling doesn't stall
- `--dry-run` — print what would happen without actually launching

Example: poll 1x, 2x and 8x B200 every 2 s and grab one of each:

```bash
python lambda_grab.py grab --each --count 1 --ssh-key my-key --poll-interval 2 \
    --instance-types gpu_1x_b200_sxm6 gpu_2x_b200_sxm6 gpu_8x_b200_sxm6
```

Example: grab two 8x B200 in us-east-1 only, named after the existing fleet (b200-us-east-1-001/-002 exist):

```bash
python lambda_grab.py grab --instance-types gpu_8x_b200_sxm6 --count 2 --ssh-key my-key \
    --region us-east-1 --region-only --name b200-us-east-1 --name-start 3 --poll-interval 2
```

A launch request that was, or may have been, accepted is never sent again:

- waiting for the instance to boot, status errors and extra-key injection are retried or reported on their own, and
  an instance that fails to come up is reported, not replaced;
- only a 4xx answer (refused: no capacity, bad request, rate limit) is retried. Any other launch error (5xx,
  timeout, lost reply) has an unknown outcome: with `--name-start` the tool looks for the instance by name for
  10 minutes and adopts it; if it never appears, or without `--name-start`, it stops with exit code 3 for you to
  check the console;
- with `--name-start`, names that already exist are adopted before polling (e.g. after a restart), but only if
  their instance type and region match; a same-name instance of another type or region stops the tool (exit 4).

Tests (offline, no API calls): `python3 test_lambda_grab.py`.

### Notifications

| Method | How to enable |
|--------|--------------|
| Terminal bell + stdout | Always on |
| Slack | Set `SLACK_WEBHOOK_URL` env var |
| Email | Set `NOTIFY_EMAIL`, `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASS` |

### Private networking

## `lambda_terminate.py`

Terminates Lambda Cloud instances by ID, or tears down everything currently running.

### Usage

```bash
# List currently running instances (with IDs)
python lambda_terminate.py list

# Terminate specific instances
python lambda_terminate.py terminate --ids i-abc123 i-def456

# Terminate ALL running instances (prompts to confirm)
python lambda_terminate.py terminate --all

# Skip the confirmation prompt
python lambda_terminate.py terminate --all --yes

# Preview without actually terminating
python lambda_terminate.py terminate --all --dry-run
```

- `--ids` — one or more instance IDs to terminate
- `--all` — terminate every running instance on the account
- `--yes` / `-y` — skip the interactive confirmation prompt
- `--dry-run` — print what would be terminated without making the API call

Requires `LAMBDA_API_KEY` (same as `lambda_grab.py`).

---

When multiple instances are launched, the script prints `/etc/hosts` entries and a one-liner to run on each node. Lambda instances in the same region share a `10.x.x.x` private network automatically — no VPN or overlay needed.

```
Private network setup
────────────────────────────────────────
All instances share Lambda's private 10.x.x.x network.
Add the following to /etc/hosts on EACH instance:

  10.10.1.1  my-experiment-0
  10.10.1.2  my-experiment-1

Run this one-liner on each instance to populate /etc/hosts:

  sudo tee -a /etc/hosts << 'EOF'
  10.10.1.1  my-experiment-0
  10.10.1.2  my-experiment-1
  EOF
```

## `hyperbolic_grab.py`

Polls Hyperbolic on-demand capacity (API v2) and rents one cluster when a matching option appears. Same safety model
as `lambda_grab.py`.

```bash
export HYPERBOLIC_API_KEY=...            # or --api-key-file F (one token; never printed)
python3 hyperbolic_grab.py options --gpu-type b300          # what is offered now (read-only)
python3 hyperbolic_grab.py rentals                          # active rentals (read-only)
python3 hyperbolic_grab.py add-ssh-key --name me --public-key-file ~/.ssh/id_ed25519.pub
python3 hyperbolic_grab.py grab --gpu-type b300 --gpu-count 16 --rdma --name fluxion-b300 \
    --ssh-key-id 123 --max-cost-cents-per-gpu-hour 1000 --dry-run
```

- **One rental per `--name` prefix.** The rental is labelled `<name>-NNN`. A lock and an attempt record live in
  `--state-dir`. The default is `$HYPERBOLIC_GRAB_STATE_DIR`, else systemd's `$STATE_DIRECTORY`, else
  `/var/lib/hyperbolic-grab` for root, else `~/.local/state/hyperbolic-grab`. Every run that shares a prefix must
  share the directory. Under systemd (root or a non-root `User=`):

  **This unit is a live rental loop: it rents (and starts billing) the first match.** Keep a spend cap in
  `ExecStart` and use `Restart=no` so a stopped run is looked at before it polls again.

  ```ini
  [Service]
  Restart=no
  StateDirectory=hyperbolic-grab
  StateDirectoryMode=0700
  # LIVE: rents one 16-GPU B300 RDMA cluster at <= $10/GPU-hour (1000 cents) when offered
  ExecStart=/usr/bin/python3 -I -u /opt/hyperbolic-grab/hyperbolic_grab.py --api-key-file /etc/hyperbolic.key \
      grab --gpu-type b300 --gpu-count 16 --rdma --name fluxion-b300 --ssh-key-id 123 \
      --max-cost-cents-per-gpu-hour 1000 --state-dir ${STATE_DIRECTORY}
  ```
- **Before every create:**
  - an unresolved earlier attempt is looked up by its label and adopted, or the run stops with exit 3;
  - a successful earlier attempt blocks with exit 4. To rent again, terminate that rental, then remove
    `<state-dir>/<name>.attempt`;
  - an active rental named `<name>-*` blocks with exit 4.
- **Caps** (`--max-cost-cents-per-hour`, `--max-cost-cents-per-gpu-hour`) apply to the total price of
  `--gpu-count` GPUs, read from an option of exactly that size. Under a cap, smaller options never match, even with
  `--allow-multi-option`.
- **Create outcomes:** a 4xx reply is a refusal and polling continues. Anything else that is not a reply with a
  `rentalId` is an unknown outcome: a redirect, 5xx, timeout or dropped connection. The tool never sends the create
  again; it looks the label up for 10 minutes, adopts the rental if it appears, and otherwise stops with exit 3.
- **Pager lines:** each final event prints one line, `OUTCOME <kind> <rentalId|-> <label>`. The kinds are
  `rented`, `adopted`, `ready`, `terminated`, `not-ready`, `duplicate` and `unknown`.

Tests (offline, loopback fake API): `python3 test_hyperbolic_grab.py`.
