# daolab — DAO use-case reservation system

Reserve a **setup** — a wired group of lab nodes — pre-provisioned for a Marvell
[DAO](https://marvellembeddedprocessors.github.io/dao/) use case. FCFS with time-share on conflict.

The lab is **two XCP-ng hosts**: `tg-01-xcp` (10.68.0.52, Intel E810 traffic-generator side) + `dpu-01-xcp` (10.68.0.53, OCTEON CN106 DPU side) with the DPU board `dpu-01` (10.68.0.190). Orchestration uses `playbooks/deploy.yml` and `playbooks/cleanup.yml` with roles. Everything that describes hardware or a use case is **data** (YAML), so scale-out = more files, zero code changes.

## Running it — one click on the dashboard deploys on the lab board

The lab today: **tb-01** = the CN10K DPU **xeon3-oct-112** (static, `10.68.0.190`, operated as
`dao-test`) plus two XCP-ng hosts for the use cases' VMs (`tg-01-xcp` 10.68.0.52 with the E810
VFs, `dpu-01-xcp` 10.68.0.53), driven through Xen Orchestra; the VMs get addresses from
**`10.68.1.0`–`10.68.2.200`**. A user opens the dashboard, clicks **Deploy** on a use case,
gives their SSH public key (pre-filled) or asks for a generated password, and gets
`ssh lab@10.68.0.190` once the slot is live; at the end of the slot the login is revoked and the
board is given back.

```
scripts/run/dev.sh --fresh          # venv + deps (incl. ansible), .env, DB, catalog, API + engine
                                    # prints tokens for alice / bob / dev-admin
# in .env, for the real board:
#   DAOLAB_RUNNER=ansible            the real playbooks (DAOLAB_RUNNER=mock: no hardware)
#   DAOLAB_ALLOW_DESTRUCTIVE=true    after the board owner's sign-off (VPP stops nginx-tls, rebinds PCI)
#   DAOLAB_DEPLOY_VMS=true           create the use cases' VMs through Xen Orchestra (default; false: DPU only)
#   DAOLAB_XO_TOKEN_FILE=~/.config/daolab/xo-token   a file holding only the XO API token
ansible-playbook -i inventory/hosts.yml playbooks/bringup.yml -e setup=tb-01 -e daolab_deploy_vms=true
daolab add-user <name> ~/.ssh/<their key>.pub     # one per user; prints their dashboard token
```

For a demo on the real board, `scripts/run/showcase.sh` does all of the above in one go: the
ansible runner, DPU only unless the caller sets `DAOLAB_DEPLOY_VMS=true` (the script keeps an
explicit `false` demo override of the canonical `.env` default), VPP, SmartNIC, the TLS proxy and ML as the
deployable use cases (`DAOLAB_DEPLOYABLE=vpp,smartnic,tls-proxy-nginx,tls-proxy-nginx-host,ml-tvm,ml-tvm-host`), one-minute slots so a click deploys
within seconds, its own DB in `var/showcase.db`. It needs SSH as `dao-test` to the board and, for its sudo, a file holding only
that password (`~/.daolab-become-dao-test`, chmod 600). `scripts/run/xo.sh` runs Xen Orchestra in
a container on `https://127.0.0.1:8443/` for the XCP-ng pools (add them in its UI).

## Status and pending work

Done: 87 of 93 tasks of the backend tasksheet ([plan/10](plan/10-backend-tasksheet.md)); B-85 is
blocked, AUD-10 is decided (no code change) and AUD-02/03/07/08 are open. The Phase 8 snapshot
tasks are tracked in [snapshot-design.md §8](plan/design/p8-gate-review/snapshot-design.md). CI
runs the whole suite on every push. On the real lab, from the dashboard:

- **VPP** end to end, DPU only and with its VMs (tgen + sink created through Xen Orchestra on
  E810 VFs, leased addresses, ping to VPP with 0% loss), cleaned up to an empty testbed.
- **Telemetry and health** (B-86, 2026-11-14): the OTel agent on the DPU and in every VM, the
  central collector, Prometheus and Jaeger; the reservation goes ready -> **healthy** (VMs up,
  SSH, VPP up, packets through VPP) and its deploy is one trace in Jaeger.
- **SmartNIC** end to end on the DPU; its `tgen` VM comes up, its host VM needs SDP VFs.
- **TLS proxy** (B-102, 2026-11-17, reservations 4-7): nginx-tls on the DPU with the CPT offload,
  a backend VM over the management network and a client VM on an E810 VF; `verify` fetches five
  payloads through the proxy, the reservation goes **healthy** with telemetry on, and cleanup puts
  nginx-tls back on its resting config.
- **TLS proxy, host mode** (`tls-proxy-nginx-host`, 2026-12-21): the same roles and verify with
  nginx terminating TLS in software in a VM on tg-01-xcp, the baseline for the DPU's CPT offload;
  the TLS Deploy dialog's "Run on: DPU / Host only" picks the mode. Both modes deployed, verified
  and cleaned up on the board.
- **ML inference, host mode** (`ml-tvm-host`, ML-HOST-01, 2026-12-29): ResNet50 with ONNX
  Runtime on the x86 CPU in a VM on tg-01-xcp, the software baseline for the MLIP, on the same
  model and input as ml-tvm's check; the ML Deploy dialog's "Run on: DPU / Host only" picks the
  mode. Both modes deployed, verified and cleaned up on the board: ResNet50 took 5.72 ms
  (174 inf/s, FP16) on the MLIP and 24.33 ms (41 inf/s, FP32) on the VM's 2 vCPUs.
- **ML on the MLIP** (2026-11-20): `ml-tvm` booked from the user dashboard; deploy binds the ML
  device and adds two 512 MB hugepages beside nginx-tls's, the smoke inference verifies from the
  DPU, the user ran ResNet50 INT8 as `lab` (2.45 ms, 408 inf/s, `Result: Success`), and End now
  left the board identical to its pre-booking snapshot. Details: [COMPLETION_LOG.md](COMPLETION_LOG.md).
- Password-mode access (login during the slot, refused after End now).

Pending:

- **B-85** — SDP VFs on `dpu-01-xcp` (`mistakes.md` F2, [docs/sdp-blocker.md](docs/sdp-blocker.md)):
  SmartNIC's host VM needs them (the TLS proxy does not: its backend uses the management network,
  `mistakes.md` Q10); the board owner's approval and a dom0 reboot.
- **AUD-02, AUD-03, AUD-07, AUD-08** (Rama): open follow-ups from the PR #39 audit
  ([plan/10](plan/10-backend-tasksheet.md) P9).
- Known gaps: SmartNIC's `verify` is a
  placeholder until its host VM can be wired.

History: [COMPLETION_LOG.md](COMPLETION_LOG.md); open findings: [mistakes.md](mistakes.md).

Then `http://<daolab host>:8080/` (users) and `/admin.html` (admins). What runs where:
`playbooks/deploy.yml` → `playbooks/apps/<app>/` (Akshay's runbook playbooks in `VPP_ansible/`
and `dao-smartnic/`, imported unchanged) → `roles/dpu_access` (the `lab` login) → VMs;
`playbooks/cleanup.yml` undoes it. Operations (quarantine, force-clean, telemetry, secrets):
[plan/08-cli-config-ops.md](plan/08-cli-config-ops.md#operations-runbook-b-91).

## Domain model (the decoupling that matters)

- **Pool** — an XCP-ng resource pool. Admin-level grouping of hosts.
- **Resource** — one reservable piece of hardware. Has a `kind` (dpu | gpu | nic | compute) and
  a `capabilities` list. Lives on an XCP-ng host that can spin up VM templates next to it.
- **Setup** — the unit users reserve: member resources + `links` (how they are wired) + a
  mermaid diagram. Capabilities of a setup = union of member capabilities + link capabilities.
- **Use case** — one YAML per DAO application variant. Declares `requires` (capabilities a setup
  must offer) and `roles` (what to provision where: a DAO app on the DPU, VMs from templates on
  the hosts). Scheduler matches `usecase.requires` ↔ `setup.capabilities`; nothing else couples them.
- **Reservation** — user + use case (or DIY) + matched setup + time slot.
  Lifecycle: queued→provisioning→ready→active→cleaning→released (quarantined if cleanup leaves
  residue; failed if the deploy fails after its retries, then cleaned up automatically).

```
daolab/
├── usecases/            one YAML per DAO use-case variant (requires, roles, verify, health)
├── setups/              one YAML per reservable setup (members, links, mermaid diagram)
├── inventory/           Ansible inventory; host_vars hold PCI BDFs, XO pools, SR-IOV networks
├── playbooks/           deploy.yml / cleanup.yml + roles/ (lease_ip, ebf_set, dpu_access, host_vm,
│                        verify, otel_agent), apps/<app>/, verify_clean / reconcile / orphans / bringup
├── service/
│   ├── config.py        env-driven settings (.env.example)
│   ├── schema.sql       frozen baseline DDL; migrations.py adds the rest (16 tables, schema v14)
│   ├── models.py        sqlite helpers
│   ├── catalog.py       load usecases/ + setups/ YAML, mirror into DB (`daolab sync`)
│   ├── scheduler.py     pure placement (asap / at, slot grid, capability match, hw_class lead)
│   ├── ipam.py          management-address leases (B-41)
│   ├── access.py        who may log in where, when (B-50)
│   ├── health.py        health verdicts from the use case's PromQL rules (B-65)
│   ├── runner.py        mock / ansible runner, one job per deploy / cleanup / reconcile
│   ├── engine.py        lifecycle loop: queued→provisioning→ready→active→cleaning→released/quarantined/failed
│   ├── xo.py            Xen Orchestra REST client the VM tasks call (B-93)
│   ├── api.py           FastAPI: catalog / setups / reservations / jobs / health / internal/* + dashboard
│   └── cli.py           `daolab` init, sync, add-user, revoke-token, reserve, status, key,
│                        approvals, snapshots, snapshot, restore (table below)
├── scripts/run/         dev.sh (venv + DB + tokens + serve), showcase.sh (the real board), xo.sh
├── deploy/              otel/ (collector, Prometheus, Jaeger), backup/ (nightly DB backup)
├── dashboard/
│   ├── user.html        use-case catalog, Deploy (auto-match or DIY), my reservations, End now
│   └── admin.html       pools → setups → resources, topology, holds, quarantine, jobs, users
└── tests/               ~3,300 tests, no hardware (the playbooks run against tests/fakelab.py)
```

Every `daolab` command (`service/cli.py`; `daolab <command> -h` gives the flags). The first four
work on the DB directly; the rest call the API with `DAOLAB_TOKEN`.

| Command | What it does |
|---|---|
| `daolab init` | create the DB or bring it to the latest schema, and seed the use-case catalog |
| `daolab sync` | mirror `usecases/` + `setups/` YAML into the DB |
| `daolab add-user <name> <key.pub> [--role admin] [--rotate]` | create a user and print their token once |
| `daolab revoke-token <name>` | make a user's token stop working now |
| `daolab reserve <usecase> <start or now> [--hours N]` | book a use case (or `diy` with `--setup`, `--template`); `--ssh-key` or `--password` for the login |
| `daolab status [--all]` | list reservations |
| `daolab key init`, `daolab key status`, `daolab key rotate [--complete or --confirm]` | your age recovery key: create it locally and enroll it, list your keys, rotate it |
| `daolab approvals cancel <approval_id>` | cancel an approved hold on your snapshots, with your key |
| `daolab snapshots` | list your snapshots |
| `daolab snapshot delete <public_id>`, `daolab snapshot cancel-delete <public_id>` | place or cancel a 24 h delete hold on one of yours |
| `daolab snapshot download <public_id> <dir>` | download a snapshot's files into a private directory |
| `daolab restore <reservation_id> <public_id>` | restore a saved snapshot into your active reservation |

## Frontend — two pages, both dumb views over the API

- **user.html** — lists the **entire** DAO use-case catalog from `GET /usecases`; availability is
  computed per row (YAML exists + some setup satisfies `requires` + a free slot). Request flow:
  pick use case → scheduler auto-matches a setup, or **DIY** mode → pick a setup + a base VM
  template per host and get bare wired VMs with no DAO app. Shows my reservations with state,
  slot, and SSH details once ready.
- **admin.html** — pools → setups → member resources drill-down; per-setup topology diagram
  rendered from the mermaid block in its YAML (the page never hardcodes topology); current holds,
  DPU hw_class, reservation queue; user management (enable/disable lab users — creation stays in
  the CLI). Requires a `role=admin` token (`users.role`: admin | user).

## Use-case catalog (from the DAO application docs)

| use case | what it is | status |
|---|---|---|
| **vpp** | FD.io VPP with crypto/IO acceleration | **deployable on tb-01** (DPU + VMs) |
| **smartnic** | DAO SmartNIC offload app | **deployable on tb-01** (DPU; host VM needs SDP VFs) |
| **tls-proxy-nginx** | NGINX TLS termination proxy, RSA/ECDSA offloaded to CPT | **deployable on tb-01** (DPU + VMs; backend over the management network, no SDP) |
| **tls-proxy-nginx-host** | NGINX TLS termination proxy in a host VM, software TLS (no DPU), the baseline for tls-proxy-nginx | **deployable on tb-01** (VMs only, needs `DAOLAB_DEPLOY_VMS=true`) |
| virtio-l2fwd | L2 forwarding between host virtio devices and wire | planned |
| ovs-offload | OVS packet-processing offload for wire↔VM | planned |
| crypto-agent | standalone crypto service with host interaction | planned |
| virtio-crypto | crypto acceleration exposed to VMs via virtio | planned |
| virtio-blkio | block-device emulation to VMs via virtio | planned |
| secgw-graph | security gateway: IPv4 routing + IPsec | planned |
| smartnic-turnkey | universal SmartNIC turnkey app | planned |
| **ml-tvm** | ML model inference on the MLIP (Marvell's shipped ResNet50 models) | **deployable on tb-01** (DPU only, no VMs) |
| **ml-tvm-host** | ResNet50 inference on the x86 CPU in a host VM (ONNX Runtime, no DPU), the baseline for ml-tvm | **deployable on tb-01** (VMs only, needs `DAOLAB_DEPLOY_VMS=true`) |
| snort-vectorscan | Snort IDS with VectorScan pattern matching | planned |
| k8s-cni-offload | Kubernetes CNI networking offload | planned |
| envoy | Envoy with accelerated TLS handshakes/crypto | planned |
| rdma | RDMA endpoint / termination modes | planned |
| nvmeof-target | NVMe-oF storage target on OCTEON | planned |

`diy` appears alongside these as a pseudo-use-case (bare setup, no DAO app). user.html renders
this table live — adding a YAML flips a row to available, no frontend change.

**ML inference, host mode** (`ml-tvm-host`, "Host only" in the ML Deploy dialog, next to "DPU"):
the check runs the same model on the same input as ml-tvm's, but in software. ml-tvm's smoke runs
Marvell's resnet50_fp16_t08_b01 on the MLIP; Marvell compiles it from the ONNX Model Zoo's
resnet50-v1-12.onnx. Host mode runs that ONNX model with ONNX Runtime 1.20.0 on the CPU, in one
VM on tg-01-xcp (the template's 2 vCPUs and 2 GiB). It uses Marvell's own -input.bin and checks
the result against its -output.bin: the same top-5, and every logit within 0.05.
`playbooks/roles/vm_ml_cpu` installs the pinned wheels and the three sha256-pinned files, and
`daolab-ml-cpu-smoke` prints the same `daolab-ml-smoke: success=1` line, plus dpdk-test-mldev's
two "Average" lines. No DPU app runs, and the VM's only role is management-network only. It
needs `DAOLAB_DEPLOY_VMS=true`, and the VM needs HTTPS access to PyPI and GitHub for its
downloads.

## Current use case — tls-proxy-nginx (separate backend)

NGINX runs **on the OCTEON** as TLS termination proxy (crypto → CPT VFs via the DPDK OpenSSL
engine). The decrypted upstream is a **separate backend web-server VM**, reached over the
**management network** (DAO_Setups TLS_Proxy_ansible "Setup 2"; no SDP VF, `mistakes.md` Q10).
The client is a VM on the TG node with an E810 VF, requesting the payloads over HTTPS.

```
client VM (curl / ab)       ──HTTPS:443──►   NGINX on OCTEON CN106      ──HTTP:80──►  backend VM (web server)
on tg-01 XCP-ng host,          25G wire      TLS termination; RSA/ECDSA    management  on tg-01 XCP-ng host,
E810 VF 10.65.0.36           to 10.65.0.190  → CPT VFs (DPDK engine)      network     serves /test/*.html
```

**Host mode** (`tls-proxy-nginx-host`, "Host only" in the TLS Deploy dialog, next to "DPU"): the
same three roles and the same verify, but the proxy is a third VM on tg-01-xcp, where nginx
terminates TLS in software (OpenSSL; one worker and nginx's default protocols and ciphers, as on
the DPU). It serves HTTPS on its own E810 VF, 10.65.0.38, and forwards /test/ to the backend
over the management network; no DPU app runs. Every role is a VM, so it needs
`DAOLAB_DEPLOY_VMS=true`. If VF-to-VF traffic on the E810 fails, the fallback is the proxy's
management address (see the comment in `playbooks/vars/dataplane.yml`).

```yaml
# usecases/tls-proxy-nginx.yml — the shape every use case follows (abridged)
name: tls-proxy-nginx
variant: separate-backend             # docs also describe: inbuilt-server (deferred)
requires: [octeon-cn106, e810, wire]  # capability match only — no hostnames
hw_class: sdp-pf1-vf8
roles:
  proxy:   {on: dpu,     app: nginx-tls, crypto: cpt-vfs, upstream: backend}
  backend: {on: tg_host, vm: tpl-ubuntu2204-dao, install: [http-server], connect: mgmt}
  client:  {on: tg_host, vm: tpl-ubuntu2204-dao, install: [ab], connect: e810-vf,
            httpcheck: ["https://{proxy_ip}/test/1KB.html"]}
verify:   # curl, not `ab -k`: the async CPT engine drops keep-alive after one request (Q12)
  from: client
  cmd: "for f in 100B 1KB 100KB 1MB 4MB; do curl -sk -o /dev/null -w '%{http_code} %{size_download}\\n' https://{proxy_ip}/test/$f.html; done"
  expect: {c1: "== 200", s1: "== 100", ..., c5: "== 200", s5: "== 4194304"}
```

```yaml
# setups/setup-01.yml — the shape every setup follows
name: setup-01
pool: lab-1
members:
  dpu-01: {kind: dpu, capabilities: [octeon-cn106, sdp], host: dpu-01-xcp}
  tg-01:  {kind: nic, capabilities: [e810],              host: tg-01-xcp}
links:
  - {a: dpu-01.eth0, b: tg-01.e810p0, capability: wire}
diagram: |                            # mermaid, rendered verbatim on admin.html
  graph LR
    C[client VM · tg-01] -- HTTPS 443 / 25G --> P[NGINX · OCTEON CN106]
    P -- HTTP 80 / SDP virtio --> B[backend VM · dpu-01 host]
```

## Implementation pipeline

The original product pipeline. The backend was built against [plan/09](plan/09-backend-system-design.md)'s
phases, tracked as P0–P7 in [plan/10](plan/10-backend-tasksheet.md); how the two ladders map:
[plan/README.md](plan/README.md#implementation-roadmap).

Each phase is independently useful. Do not start phase N+1 until phase N's checkpoint passes.

### Phase 0 — bootstrap (30 min)
```
python -m venv .venv && . .venv/bin/activate
make setup && cp .env.example .env
daolab init && make test            # scheduler tests pass, no hardware needed
```

### Phase 1 — hardware truth (the only risky phase)
> Built since: the four playbooks below became roles of one `playbooks/deploy.yml` (+
> `cleanup.yml`), and on the real board the DPU apps are run by Akshay's runbook playbooks
> (`VPP_ansible/`, `dao-smartnic/`); `playbooks/bringup.yml` checks a board is ready. See
> [plan/05](plan/05-provisioning.md). The steps below are the original manual bring-up.

Goal: run every playbook by hand, once, successfully, for tls-proxy-nginx.
1. On the DPU: `lspci -D`, `ls /sys/bus/platform/devices` → fill `inventory/host_vars/dpu-01.yml:bdf`.
2. On each XCP-ng host: `xl pci-assignable-list`, `xe sr-list` → fill `*_xcp.yml`.
3. One-time dom0 prep: add every VF you will ever pass through (E810 VFs on tg-01-xcp, SDP VFs on
   dpu-01-xcp) to `/etc/modprobe.d/pciback.conf`, reboot dom0 once.
4. Build one base template `tpl-ubuntu2204-dao` (xe-guest-utilities + first-boot script that reads
   `vm-data/user`, `vm-data/ssh_key` from xenstore and creates the user). Role software (http
   server / ab + h2load) is installed by `host_vm.yml` per the use case's `roles`, not baked in.
5. On the OCTEON: install `cpt-firmware-cn10k`, bind CPT VFs (= nproc) to vfio-pci, build DAO
   NGINX with the DPDK OpenSSL engine — this becomes `dpu_prepare.yml`. Implement
   `playbooks/roles/ebf_set` for your board, or leave the stub and flash the hw_class manually.
6. Run, in order, with `-e reservation_id=0 -e usecase=tls-proxy-nginx -e setup=setup-01
   -e user=<you> -e ssh_pubkey="$(cat ~/.ssh/id_ed25519.pub)"`:
   `ansible-playbook -i inventory/hosts.yml playbooks/dpu_prepare.yml`, then `host_vm.yml`,
   `verify.yml`, `teardown.yml`. (host_vm.yml posts VM IPs to the API — start `make api` first,
   or comment that task out for the manual run.)
Checkpoint: from the client VM, `h2load -n1000 https://<proxy_ip>/` returns 1000×200 and the
backend VM's access log shows plain-HTTP hits.

### Phase 2 — scheduling without hardware
```
daolab sync                                       # usecases/ + setups/ → DB
daolab add-user hrushi ~/.ssh/id_ed25519.pub      # prints token; --role admin for admins
make api                                          # http://localhost:8080
DAOLAB_TOKEN=<token> daolab reserve tls-proxy-nginx 2026-09-01T10:00 --hours 2
daolab status
```
Checkpoint: two overlapping reserve calls → second one is shifted to the next slot; reserving a
use case whose `requires` no setup meets → rejected naming the missing capability; user.html
shows the catalog with correct availability; admin.html renders setup-01's diagram.

### Phase 3 — automation loop
`make engine` (or install as a systemd timer running `python -m service.engine` every minute).
Checkpoint: a reservation created for "now" goes queued→provisioning→ready on its own and
admin.html shows setup-01 as held; at end_at it goes back to free.

### Phase 4 — harden and scale out
- Add remaining use-case YAMLs (copy `tls-proxy-nginx.yml`; change `requires`, `roles`, `verify`).
- Add a second setup YAML (even with fake resources) to prove N-setup capability matching.
- `roles/verify`: per-use-case traffic smoke driven by the YAML's `verify` block (exit code + parsed numbers, B-95).
- Webhook on `ready` (one `httpx.post` in engine) so external automation can react.
- Move sqlite → Postgres only if you get >1 API worker.

## Design invariants (keep these true)
- Use cases and setups are data, never code. New app = one YAML; new setup = one YAML + inventory.
- Scheduler matches capabilities, never hostnames, and has no I/O other than the DB handle it is
  given → always unit-testable.
- Every playbook is idempotent → engine retry = run again.
- Passthrough setup (pciback) is one-time in dom0, never per reservation.
- DPU keeps its last hw_class after teardown; only a differing next use case triggers an EBF change.
- Dashboards are views over the API only; diagrams live in setup YAML, so no topology in frontend code.
