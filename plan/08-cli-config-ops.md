# CLI, configuration, and operations

Part of the daolab implementation plan — see [README.md](README.md) for the doc map.

This document specifies `service/cli.py` (the `daolab` console script), `service/config.py`
(the `.env` settings surface), the `Makefile`, deployment as systemd units, and day-2
operations: backups, token hygiene, troubleshooting. The API semantics behind the CLI live in
[02-backend-api.md](02-backend-api.md); engine mechanics in
[04-lifecycle-engine.md](04-lifecycle-engine.md); playbooks and inventory in
[05-provisioning.md](05-provisioning.md).

## CLI reference — `daolab init | sync | add-user | revoke-token | reserve | status | key | approvals | snapshots | snapshot | restore`

Installed by `pyproject.toml` as console script `daolab = "service.cli:main"` (`make setup`).
`init`, `sync`, `add-user` and `revoke-token` open the DB directly at `DAOLAB_DB_PATH`; every
other command is a thin HTTP client over `DAOLAB_API_URL` authenticating with `DAOLAB_TOKEN`.
The user's age identity stays on their own machine at `DAOLAB_IDENTITY_FILE` (default
`~/.config/daolab/age-identity.txt`) and never goes to the API: `key init` and `key rotate`
write it, and `approvals cancel`, `snapshot delete`, `snapshot cancel-delete` and `restore` use
it to answer a challenge or unwrap a snapshot's key. **Exit codes, all commands: `0` success,
`1` any error** (validation failure, API error response, duplicate user, a restore job that
failed); argparse's own usage errors exit `2`. Errors print to stderr as
`error: <code>: <message>` using the API error model's `code` when the error came from the API.
All timestamps are UTC ISO-8601 `YYYY-MM-DDTHH:MM:SSZ`; `reserve` additionally accepts
`YYYY-MM-DDTHH:MM` (interpreted as UTC) and the literal `now`.

| Command | Arguments | Flags | Talks to |
|---|---|---|---|
| `init` | — | — | DB |
| `sync` | — | — | DB |
| `add-user` | `USERNAME PUBKEY_PATH` | `--role {admin,user}` (default `user`), `--rotate` | DB |
| `revoke-token` | `USERNAME` | — | DB |
| `reserve` | `USECASE START` | `--hours N` (default `1`), `--setup NAME`, `--template HOST=TEMPLATE` (repeatable), `--ssh-key PUBKEY_PATH`, `--password` | API |
| `status` | — | `--all` (admin token required) | API |
| `key init` | — | — | API, local identity |
| `key status` | — | — | API |
| `key rotate` | — | `--complete` or `--confirm` | API, local identity |
| `approvals cancel` | `APPROVAL_ID` | — | API, local identity |
| `snapshots` | — | — | API |
| `snapshot delete` | `PUBLIC_ID` | — | API, local identity |
| `snapshot cancel-delete` | `PUBLIC_ID` | — | API, local identity |
| `snapshot download` | `PUBLIC_ID DIR` | — | API |
| `restore` | `RESERVATION_ID PUBLIC_ID` | — | API, local identity |

### `daolab init`

Creates the sqlite file at `DAOLAB_DB_PATH`, applies `service/schema.sql` and every pending
migration (`service/migrations.py`), enables WAL, seeds
the 15 planned catalog rows from the README use-case table (`yaml_path` NULL) plus the `diy`
pseudo-row (`yaml_path = 'builtin'`). Idempotent: safe to re-run, never overwrites existing rows.

After upgrading to a build with a newer schema (e.g. B-104 PR B: v13 -> v14), run `daolab init`
once per DB before starting the engine. The engine refuses any version mismatch
(`engine.py:629-633`). `daolab init` is idempotent and refuses DBs from the reverted Phase 8
attempt.

```
$ daolab init
db: ./daolab.db (journal_mode=wal)
schema: v14 (applied: v1, v2, v3, v4, v5, v6, v7, v8, v9, v10, v11, v12, v13, v14)
usecases seeded: 15 planned + diy
```

That is a fresh DB. On a v13 DB the schema line reads `schema: v14 (applied: v14)`, and when
nothing is pending, `schema: v14 (up to date)`.

### `daolab sync`

Loads and validates every `usecases/*.yml` and `setups/*.yml` (`DAOLAB_USECASES_DIR`,
`DAOLAB_SETUPS_DIR`), mirrors them into the DB (upsert by `name`), auto-creates pools,
recomputes capability unions, refreshes `resources` rows. Rows whose YAML disappeared are
deleted unless referenced by a reservation not in `released`/`failed` — then sync fails naming
the blocking reservation. On any validation error: exit `1`, one `file: field: problem` line
per error, **write nothing**.

```
$ daolab sync
setups: setup-01 (pool lab-1, capabilities: e810, octeon-cn106, sdp, wire)
usecases: tls-proxy-nginx (variant separate-backend) -> active
ok

$ daolab sync        # after a bad edit
usecases/tls-proxy-nginx.yml: requires: must be a non-empty list
$ echo $?
1
```

### `daolab add-user USERNAME PUBKEY_PATH [--role {admin,user}]`

Reads the SSH public key file, generates `secrets.token_urlsafe(32)`, stores only
`sha256(token).hexdigest()` in `users.token_hash`, and prints the plaintext token **exactly
once** as `token: <token>` — it is unrecoverable afterwards (see Security operations for
rotation). Duplicate username → exit `1` (`--rotate` replaces the token instead). Default role
is `user`. The token expires after `DAOLAB_TOKEN_TTL_DAYS` (B-101), printed as `expires:`.

```
$ daolab add-user hrushi ~/.ssh/id_ed25519.pub
token: 4qXo9vGm1cT7ZfWkH2sYpBad3nRjLu8eKQxOI5wDyhc
expires: 2027-02-02T10:00:00Z

$ daolab add-user ops ~/.ssh/id_ed25519.pub --role admin
token: kV7dPq2zXnJ4mW9sRtY6bC1gHf8aLoE3uNiT5wZxQjM
expires: 2027-02-02T10:00:00Z
```

### `daolab revoke-token USERNAME`

The user's current token stops working immediately (B-101); the row, reservations and audit
history stay. Unknown username → exit `1`. Issue a new token with `add-user … --rotate`.

```
$ daolab revoke-token hrushi
revoked: hrushi
```

### `daolab reserve USECASE START [--hours N] [--setup NAME] [--template HOST=TEMPLATE ...]`

`START` is `YYYY-MM-DDTHH:MM[:SS]` (UTC) or `now`. `--hours` positive integer, default `1`.
`--setup` and `--template` (one per VM host of the setup) are **required when `USECASE` is
`diy` and forbidden otherwise** — violations surface as the API's `422 validation_error`.
Calls `POST /reservations`; prints the granted reservation (`id`, `setup`,
`start_at → end_at`, `state`) and, when slot-shifted, a line `shifted from
<requested_start_at>`. Slot conflicts are never errors ([03-scheduler.md](03-scheduler.md)).

```
$ DAOLAB_TOKEN=<token> daolab reserve tls-proxy-nginx 2026-09-01T10:00 --hours 2
id: 12  setup: setup-01  state: queued
slot: 2026-09-01T10:00:00Z -> 2026-09-01T12:00:00Z

$ DAOLAB_TOKEN=<token> daolab reserve tls-proxy-nginx 2026-09-01T10:00 --hours 2
id: 13  setup: setup-01  state: queued
slot: 2026-09-01T12:00:00Z -> 2026-09-01T14:00:00Z
shifted from 2026-09-01T10:00:00Z

$ DAOLAB_TOKEN=<token> daolab reserve diy now --hours 4 --setup setup-01 \
    --template dpu-01-xcp=tpl-ubuntu2204-dao --template tg-01-xcp=tpl-ubuntu2204-dao
id: 14  setup: setup-01  state: queued
slot: 2026-08-30T12:00:00Z -> 2026-08-30T16:00:00Z

$ DAOLAB_TOKEN=<token> daolab reserve ovs-offload now
error: usecase_unavailable: ovs-offload is planned (no YAML yet)
$ echo $?
1
```

### `daolab status [--all]`

Calls `GET /reservations` (`?all=1` with `--all`; admin token required). One row per
reservation: `id`, `usecase`, `setup`, `state`, `start_at`, `end_at`; for `ready`/`active`
reservations also one `ssh <user>@<ip>` line per VM role (`on: dpu` roles have no VM, hence no
ssh line — the proxy is reached at its posted `ip`).

```
$ DAOLAB_TOKEN=<token> daolab status
id  usecase          setup     state     start_at              end_at
12  tls-proxy-nginx  setup-01  ready     2026-09-01T10:00:00Z  2026-09-01T12:00:00Z
      ssh hrushi@10.20.0.21   (backend)
      ssh hrushi@10.20.0.31   (client)
13  tls-proxy-nginx  setup-01  queued    2026-09-01T12:00:00Z  2026-09-01T14:00:00Z
```

## Configuration reference — `.env.example`

`service/config.py` loads `.env` from the repo root via `python-dotenv`; real environment
variables take precedence over `.env` values (dotenv default). `.env.example` lists every
setting with its default; `cp .env.example .env` is part of Phase 0. Keep lines as plain
`KEY=value` (no `export`, no quotes) so the same file doubles as a systemd `EnvironmentFile`
(see Deployment).

| Variable | Default | Read by | Meaning |
|---|---|---|---|
| `DAOLAB_DB_PATH` | `./daolab.db` | cli, api, engine | Path to the sqlite database file. |
| `DAOLAB_API_HOST` | `0.0.0.0` | api | Bind address for `make api`. |
| `DAOLAB_API_PORT` | `8080` | api | Bind port for `make api`. |
| `DAOLAB_API_URL` | `http://localhost:8080` | cli, engine | API base URL used by the CLI and passed to playbooks (extravar `daolab_api_url`) for the VM-IP callback. |
| `DAOLAB_TOKEN` | *(empty)* | cli | Bearer token for `daolab reserve` / `daolab status` — per user, not in `.env` on shared machines. |
| `DAOLAB_INTERNAL_SECRET` | *(empty — must be set)* | api, engine | Shared secret for `POST /internal/vm-ip` (`X-Daolab-Secret`); passed to playbooks as `daolab_internal_secret`. API refuses the callback while empty. |
| `DAOLAB_USECASES_DIR` | `./usecases` | cli (sync) | Directory scanned by `daolab sync`. |
| `DAOLAB_SETUPS_DIR` | `./setups` | cli (sync) | Directory scanned by `daolab sync`. |
| `DAOLAB_INVENTORY` | `./inventory/hosts.yml` | engine (runner) | Ansible inventory passed to every playbook run. |
| `DAOLAB_PLAYBOOKS_DIR` | `./playbooks` | engine (runner) | Directory containing `deploy.yml`, `cleanup.yml`, `verify_clean.yml`, `reconcile.yml`, `orphans.yml`, `bringup.yml` and their roles. |
| `DAOLAB_DASHBOARD_DIR` | `./dashboard` | api | Static directory served by `api.py` (`user.html`, `admin.html`). |
| `DAOLAB_HW_CLASS_LEAD_MIN` | `15` | api (scheduler), engine | Lead minutes before `start_at` when the use case's `hw_class` differs from the DPU's current one (EBF reflash time). |
| `DAOLAB_PROVISION_LEAD_MIN` | `5` | api (scheduler), engine | Lead minutes before `start_at` when no `hw_class` change is needed. |
| `DAOLAB_ENGINE_INTERVAL_SEC` | `60` | engine | Sleep between ticks in `python -m service.engine --loop`. |
| `DAOLAB_MAX_RETRIES` | `3` | engine | Playbook retries per phase before `failed`. |
| `DAOLAB_SCHED_HORIZON_HOURS` | `168` | api (scheduler) | Slot-shift / availability search horizon (7 days). |
| `DAOLAB_WEBHOOK_URL` | *(empty)* | engine | If set, engine POSTs the reservation object here on entering `ready` (Phase 4). |
| `DAOLAB_LOG_LEVEL` | `INFO` | api, engine, cli | Log level for api/engine/cli. |

## Make targets

One `Makefile` at repo root; dependencies come from `pyproject.toml` (there is no
`requirements.txt`).

| Target | Command | Purpose |
|---|---|---|
| `setup` | `python -m pip install -e .` | Install dependencies + the `daolab` console script into the active venv. |
| `test` | `python -m pytest tests/ -q` | Scheduler unit tests — run without hardware. |
| `api` | `python -m uvicorn service.api:app --host $(DAOLAB_API_HOST) --port $(DAOLAB_API_PORT)` | Serve the API + dashboards (defaults → `http://localhost:8080`). |
| `engine` | `python -m service.engine --loop` | Lifecycle loop, one tick per `DAOLAB_ENGINE_INTERVAL_SEC`. `python -m service.engine` with no flag runs **one tick and exits** — that form is for the systemd timer. |

## Deployment — systemd units and logs

Production layout: repo checkout at `/opt/daolab`, venv at `/opt/daolab/.venv`, settings in
`/opt/daolab/.env` (with `DAOLAB_INTERNAL_SECRET` set and `DAOLAB_API_URL` pointing at the API
host's lab address so playbook callbacks resolve). Two units share the sqlite file through WAL:

```mermaid
graph LR
  T[daolab-engine.timer<br>OnCalendar every minute] --> E[daolab-engine.service<br>python -m service.engine — one tick]
  C[CLI + dashboards] -- "HTTP :8080" --> A[daolab-api.service<br>uvicorn service.api:app]
  E --> P[runner.py → ansible-playbook]
  P -- "POST /internal/vm-ip" --> A
  A --- D[("daolab.db (WAL)")]
  E --- D
```

```ini
# /etc/systemd/system/daolab-api.service
[Unit]
Description=daolab API and dashboards
After=network.target

[Service]
User=daolab
WorkingDirectory=/opt/daolab
EnvironmentFile=/opt/daolab/.env
ExecStart=/opt/daolab/.venv/bin/python -m uvicorn service.api:app --host ${DAOLAB_API_HOST} --port ${DAOLAB_API_PORT}
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

```ini
# /etc/systemd/system/daolab-engine.service
[Unit]
Description=daolab engine tick (single pass)
After=daolab-api.service

[Service]
Type=oneshot
User=daolab
WorkingDirectory=/opt/daolab
EnvironmentFile=/opt/daolab/.env
ExecStart=/opt/daolab/.venv/bin/python -m service.engine
```

```ini
# /etc/systemd/system/daolab-engine.timer
[Unit]
Description=Run the daolab engine every minute

[Timer]
OnCalendar=*-*-* *:*:00
Persistent=true

[Install]
WantedBy=timers.target
```

```
systemctl daemon-reload
systemctl enable --now daolab-api.service daolab-engine.timer
curl -s http://localhost:8080/health        # {"status": "ok"}
```

The oneshot single-tick engine makes the timer safe: overlapping ticks cannot happen
(systemd will not start the service while a previous run is active), and the engine's
single-flight-per-setup rule ([04-lifecycle-engine.md](04-lifecycle-engine.md)) bounds work per
tick. **Logs**: api and engine log to stdout at `DAOLAB_LOG_LEVEL`, captured by journald —
`journalctl -u daolab-api -f` and `journalctl -u daolab-engine --since -1h`. The
ansible-runner event stream returned by each `runner.py` call is logged by the engine, so a
failing playbook's task output appears under `daolab-engine`.

## Database operations

- **WAL mode** — `models.py` executes `PRAGMA journal_mode=WAL` and `PRAGMA foreign_keys=ON`
  on every connection; WAL is what lets the `api` and `engine` processes share the file safely.
  Sidecar files `daolab.db-wal` / `daolab.db-shm` appear next to `DAOLAB_DB_PATH`; keep the DB
  on a local filesystem (WAL's shared memory does not work over network mounts).
- **Backup** — never `cp` the live file; use sqlite's online backup, safe under WAL while both
  units run:
  ```
  sqlite3 /opt/daolab/daolab.db ".backup '/opt/daolab/backups/daolab-$(date -u +%Y%m%dT%H%M%SZ).db'"
  ```
  Nightly: `deploy/backup/daolab-backup.timer` runs `deploy/backup/backup-db.sh` at 02:30 (the
  same online backup, checked with `PRAGMA integrity_check`, pruned after
  `DAOLAB_BACKUP_KEEP_DAYS`, default 14). Install and restore steps:
  [`deploy/backup/README.md`](../deploy/backup/README.md). Restore in short: stop
  `daolab-api.service` and `daolab-engine.timer`, replace `daolab.db`, delete stale
  `-wal`/`-shm` files, `daolab init`, start again.
- **Schema evolution** — `service/schema.sql` is the frozen v0 baseline. Every later change is
  an append-only, numbered migration in `service/migrations.py`, tracked by
  `PRAGMA user_version` and applied by `daolab init`, each in one transaction with its version
  bump. `daolab init` refuses a DB newer than the code (`SchemaTooNew`) and a DB with the
  reverted Phase 8 shapes (`RevertedSchema`). Catalog tables (`pools`, `setups`, `resources`,
  `usecases`) are fully regenerable from YAML via `daolab sync`; the rest carry state (`users`,
  `reservations`, `vms`, `jobs`, `ip_leases`, `audit_events`, `health_snapshots`, and since v14
  `keys`, `key_challenges`, `admin_approvals`, `snapshots`; `ip_pools` is re-synced from
  `DAOLAB_IP_POOL`) — back them up (`deploy/backup/`, B-101). Dev databases are simply deleted
  and rebuilt (`daolab init` + `daolab sync` + `daolab add-user`).
- **Postgres trigger** — exactly one condition, per README Phase 4: move sqlite → Postgres
  **only if you get >1 API worker**. Data volume, user count, and uptime wishes are not
  triggers; a single uvicorn worker plus WAL covers this system's write rates.

## Security operations

- **Token storage** — `users.token_hash` holds only the SHA-256 hex of the bearer token; the
  plaintext exists once, on `add-user` stdout (`token: <token>`). A lost token cannot be
  recovered, only rotated.
- **Token expiry (B-101)** — `add-user` sets `users.token_expires_at` to now +
  `DAOLAB_TOKEN_TTL_DAYS` (default 90; `0` = never) and prints it (`expires: …`). Past it the
  API answers `401 unauthorized` with `detail.reason = "token_expired"`; `/whoami` shows the
  date. Tokens issued before schema v11 have no expiry (NULL) until rotated.
- **Token rotation** — `daolab add-user <user> <pubkey> --rotate` gives an existing user a new
  token (and a new expiry); the old one stops working at once and the user's reservations stay.
- **Token revocation** — `daolab revoke-token <user>` makes the current token stop working
  immediately without deleting the row (reservations and audit events reference it); rotate
  to issue a new one.
- **Disabling vs deleting** — to cut off a user, disable them from `admin.html`
  (`PATCH /users/{id}`, `{"enabled": false}`): the token stops working immediately
  (`403 user_disabled`) and reservation history stays intact. Rows are never deleted: a
  leaked token is ended with `revoke-token` and replaced with `add-user --rotate`.
- **Internal callback secret** — generate once with
  `python -c 'import secrets; print(secrets.token_urlsafe(32))'`, set as
  `DAOLAB_INTERNAL_SECRET` in `.env`. The API compares `X-Daolab-Secret` with
  `hmac.compare_digest` and refuses `POST /internal/vm-ip` while the variable is empty. The
  engine hands it to playbooks as extravar `daolab_internal_secret`. Rotate by editing `.env`
  and restarting `daolab-api.service` while no reservation is in `provisioning`
  (`daolab status --all`) — in-flight playbook runs carry the old value.
- **Lab network only** — tokens travel as plain bearer headers over HTTP, so the lab network
  is the perimeter. Bind `DAOLAB_API_HOST` to the lab-facing interface (the `0.0.0.0` default
  is acceptable only on a machine with no other network path), firewall port
  `DAOLAB_API_PORT` to the lab subnet, and never port-forward the API beyond it. The XCP-ng
  hosts and provisioned VMs must reach `DAOLAB_API_URL` for the VM-IP callback, so the API
  host lives on the same lab network as everything in `inventory/hosts.yml`. Dashboards keep
  the pasted token in browser `localStorage` ([06-frontend.md](06-frontend.md)) — use per-user
  tokens, never a shared one.

## Developer workflow — everything without hardware

Only playbook execution touches hardware; the scheduler is pure placement over its DB handle
and the API and dashboards run against sqlite alone. The one-shot path is
`scripts/run/dev.sh` (`--fresh` wipes the dev DB first): it creates the venv, installs, writes
`.env` with a generated internal secret, runs `init` + `sync`, rotates the two dev users
(`dev`, `dev-admin`) so it can print their tokens on every run, and serves API + dashboards in
the foreground. The manual Phase-0 bootstrap it automates:

```
python -m venv .venv && . .venv/bin/activate
make setup
cp .env.example .env          # set DAOLAB_INTERNAL_SECRET even in dev
daolab init
make test                     # scheduler tests pass, no hardware needed
```

**Test layout under `tests/`** — the canonical file is `tests/test_scheduler.py`: each test
opens `sqlite3.connect(":memory:")`, applies `service/schema.sql`, inserts fixture `setups` /
`resources` / `usecases` / `reservations` rows, and calls `scheduler.py` directly with a fixed
`now` — covering FCFS order, slot-shift, capability matching, the `hw_class` lead-time gap,
and the `DAOLAB_SCHED_HORIZON_HOURS` bound ([03-scheduler.md](03-scheduler.md)). New test
modules follow `tests/test_<module>.py` (e.g. `tests/test_catalog.py` for sync validation
errors, `tests/test_api.py` on FastAPI's `TestClient` over an in-memory DB). `make test` runs
the whole directory.

**Seeding data for frontend work** — populate real rows through the real code paths, then
point a browser at `http://localhost:8080`:

```
daolab sync                                        # loads usecases/tls-proxy-nginx.yml + setups/setup-01.yml
daolab add-user dev ~/.ssh/id_ed25519.pub          # note the token
daolab add-user dev-admin ~/.ssh/id_ed25519.pub --role admin
make api
DAOLAB_TOKEN=<dev token> daolab reserve tls-proxy-nginx 2026-09-01T10:00 --hours 2
DAOLAB_TOKEN=<dev token> daolab reserve tls-proxy-nginx 2026-09-01T10:00 --hours 2   # exercises slot-shift
```

Reserve future slots so rows stay `queued`; do not run `make engine` on a machine without
hardware unless you *want* due reservations to march to `failed` (itself a fair way to style
the failure UI). To fake a `ready` reservation for dashboard styling, edit the throwaway dev
DB by hand:

```
sqlite3 daolab.db "
UPDATE reservations SET state='ready' WHERE id=1;
INSERT INTO vms (reservation_id, role, host, template, name, ip, created_at, updated_at)
VALUES (1,'client','tg-01-xcp','tpl-ubuntu2204-dao','daolab-r1-client','10.20.0.31',
        strftime('%Y-%m-%dT%H:%M:%SZ','now'), strftime('%Y-%m-%dT%H:%M:%SZ','now'));"
```

Dev-only trick — production state changes belong to the engine and API exclusively.

## Troubleshooting

| Symptom | Likely cause | Remedy |
|---|---|---|
| Reservation stuck in `provisioning`, `retries` climbing on each engine tick | A playbook fails repeatedly — typically a wrong `bdf` in `inventory/host_vars/dpu-01.yml` or a VF missing from `/etc/modprobe.d/pciback.conf` (one-time dom0 prep skipped, needs a dom0 reboot) | Read the runner event stream in `journalctl -u daolab-engine`; fix inventory/dom0. Playbooks are idempotent, so the engine's retry is just "run again". After `DAOLAB_MAX_RETRIES` the reservation goes `failed` with `failure_reason` set — fix, then create a new reservation. |
| `daolab reserve` exits 1 with `unmet_capability` naming a missing capability list | No setup's `capabilities` ⊇ the use case's `requires` — usually `daolab sync` was not re-run after editing a setup YAML, or a `links` entry (e.g. `capability: wire`) is missing so the union lacks it | Add the capability or link to `setups/<name>.yml`, run `daolab sync`, confirm via `GET /setups` that the sorted union now covers `requires`. The error's `detail.closest_setup` names the nearest miss. |
| The deploy's `ebf_set` step fails inside `playbooks/roles/ebf_set` (stub not implemented) | The use case declares an `hw_class` different from the DPU's `resources.hw_class`, so the engine invoked the EBF reflash path, but `ebf_set` is still the stub | Implement `playbooks/roles/ebf_set` for the board (README Phase 1 step 5), or flash the board manually and record it: `sqlite3 daolab.db "UPDATE resources SET hw_class='sdp-pf1-vf8' WHERE name='dpu-01';"` — matching `hw_class` values never trigger `ebf_set`. |
| Playbooks succeed but the reservation never reaches `ready`; `vms.ip` stays NULL (VM IP never posted) | `POST /internal/vm-ip` never lands: `DAOLAB_INTERNAL_SECRET` empty (API refuses the callback), `DAOLAB_API_URL` unreachable from where `deploy.yml` runs (a `localhost` default pointing at the wrong machine), or `tpl-ubuntu2204-dao` lacks xe-guest-utilities so there is no IP to report | Set the secret and restart `daolab-api.service`; set `DAOLAB_API_URL` to the API host's lab address; rebuild the template per README Phase 1 step 4. Verify with `curl -H "X-Daolab-Secret: ..." -H 'Content-Type: application/json' -d '{"reservation_id":12,"role":"client","ip":"<its leased address>"}' $DAOLAB_API_URL/internal/vm-ip`; since B-97 any other address is `403 ip_mismatch`, and a reservation not `provisioning`/`ready`/`active` is `409 invalid_state`. |
| `daolab reserve`/`status` exit 1 with `unauthorized` | `DAOLAB_TOKEN` unset, mistyped, or rotated away | Export the current token; if lost, rotate (Security operations above). |
| Catalog row shows `planned` on user.html although its YAML exists | `daolab sync` not run since the YAML was added — `status` flips on `yaml_path` | Run `daolab sync`; the row flips to `active` with no frontend change. |
| Setup shows a quarantine banner on admin.html after `end_at` | The cleanup could not prove the testbed clean (`verify_clean` found residue and `reconcile` did not remove it) → the reservation is `quarantined` and the setup is not started again | Look at the cleanup / reconcile job's steps and log on admin.html, fix the cause, then **Force-clean** the setup (`POST /admin/setups/<name>/force-clean`, audit-logged): it reconciles, verifies and clears the quarantine. |
| `daolab sync` exits 1 printing `file: field: problem` lines | YAML validation failure (unknown key, missing required field, name ≠ file stem) | Fix the named field(s); nothing was written, so re-run `daolab sync` when clean. |
