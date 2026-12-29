# Completion log

What has been finished, newest first, with the evidence for each. The task list is
[plan/10](plan/10-backend-tasksheet.md); open findings are in [mistakes.md](mistakes.md).

## Where things stand (2026-12-22)

| | |
|---|---|
| Backend tasksheet | 87 of 93 tasks `done` (code + tests on `rama`); B-85 `blocked` on SDP VFs; AUD-10 `decided` (no code change); AUD-02, AUD-03, AUD-07, AUD-08 open (Rama) |
| Phase 8 (snapshots) | tracked in [snapshot-design.md §8](plan/design/p8-gate-review/snapshot-design.md), not in plan/10 |
| Pending | B-85: SDP VFs on `dpu-01-xcp` ([docs/sdp-blocker.md](docs/sdp-blocker.md)); the four open audit follow-ups |
| Tests | CI runs the whole suite on every push (B-101) |
| Real hardware | VPP with its VMs end to end (DPU + tgen/sink through XO), healthy, released, traced in Jaeger; the TLS proxy with its backend and client VMs end to end (B-102), and in host mode with software TLS in a VM (2026-12-21); SmartNIC on the DPU; ML on the MLIP (2026-11-20), and in host mode with ONNX Runtime in a VM (2026-12-29); password-mode access |
| Not yet on hardware | SmartNIC's host VM (SDP VFs) |

## 2026-12-29 — ML inference host mode (ML-HOST-01)

- **ML-HOST-01** (PR #51): the `ml-tvm-host` use case, ResNet50 on
  the x86 CPU with ONNX Runtime 1.20.0 in a VM on tg-01-xcp, as the software baseline for the
  MLIP (`ml-tvm`). The same model (the ONNX Model Zoo's resnet50-v1-12.onnx, which Marvell's
  resnet50_fp16_t08_b01 is compiled from), the same input bytes and the same reference output as
  ml-tvm's smoke. The pins (wheels and the three files' sha256) were checked by hand on 24 Dec.
  `playbooks/roles/vm_ml_cpu` sets the VM up; `daolab-ml-cpu-smoke` checks the top-5 and a 0.05
  tolerance and prints the success line ml-tvm's verify parses. The ML Deploy dialog gets its own
  "Run on: DPU / Host only" texts, and its DPU login line now follows the selected option. On the
  board (2026-12-29, xeon3-oct-112): ml-tvm 5.72 ms / 174 inf/s (FP16, MLIP), ml-tvm-host
  24.33 ms / 41 inf/s (FP32, 2 vCPUs), both `Result: Success`; the board and XO were back at
  rest after End.

## 2026-12-22 — PR #39 audit follow-ups, the TLS proxy's host mode, VM password hash

Merged into `rama` from 19 to 22 Dec, each with a merge commit (its hash first, then the PR's
own commits).

- **PR #39** (`1783cac`, 19 Dec): the end-to-end audit (`AUDIT_REPORT.md`) and its follow-up
  rows (plan/10 P9). The failed-save cleanup: a `failed` snapshot row is kept only while its
  reservation can still retry the save, and deleted once the reservation is released or gone
  (`efe21db`, `e0ef090`). AUD-01: the reset test keeps its `failed` row (`12c2a0d`).
- **PR #40** (`752f7c3`, 19 Dec), AUD-04: `_start_due` re-checks the setup's availability
  inside the provisioning transaction (`a19791d`).
- **PR #41** (`48df77a`, 20 Dec), AUD-05: an unexpected exception after a job is claimed fails
  that job with a fixed code and the tick goes on. A mutating job's code is
  `engine_error:<kind>`; its setup is quarantined, and a crashed cleanup or deploy moves its
  reservation to `quarantined` or `failed` (`5557cde`, `728b5ba`, `bccd84f`).
- **PR #42** (`d02e439`, 19 Dec), AUD-18: a health sample from the future (beyond a small slack)
  gives `unknown`; XO path ids are URL-encoded, so `/?#` stay in one segment (`fad1fc3`).
- **PR #44** (`bcca590`, 20 Dec), AUD-06: the access password reaches the playbooks only through
  a 0600 runtime file for that run, never in extravars or the job folder (`8395169`).
- **PR #45** (`288210a`, 21 Dec) and **PR #46** (`d026ee6`, 21 Dec), TLS-HOST-01: the
  `tls-proxy-nginx-host` use case, nginx terminating TLS in software in a VM on tg-01-xcp as the
  baseline for the DPU's CPT offload (`9a9b911`); the user dashboard shows it and
  `tls-proxy-nginx` as one row whose Deploy dialog asks "Run on: DPU / Host only" (`cabc5c5`).
  Both modes deployed, verified and cleaned up on the real board on 21 Dec.
- **PR #48** (`37582af`, 22 Dec), AUD-06b: a password booking's VMs get a SHA-512 crypt hash of
  the password in cloud-init (`passwd`), never the password (`131bf52`). This closes what AUD-06
  left open: the seed travels through xenstore and stays on the VM.
- **PR #47** (`8d1ec61`, 22 Dec), AUD-11/12/13/16/17: catalog app names allowlisted and their
  playbook directory required; `daolab snapshot download` checks the id and writes 0600 files in
  a private directory, never through a symlink; settings out of range fail at startup with the
  variable's name; SSE uses a short-lived DB connection per poll with a heartbeat; the dashboard's
  diagram fallback uses `textContent` and the key rewrap creates its directory 0700 (`18a0287`).
- **This docs PR**, AUD-09 and AUD-14: plan/09 documents the lost-key reset's deletion order
  and its retry, and names every table, reservation state and job kind of schema v14; plan/01 is
  marked historical; README lists every `daolab` command; these counts are recomputed; a new
  `tests/test_docs_parity.py` keeps all of that in step with the code; `deploy/tripwire/README.md`
  no longer presents the board's first baseline version as its current one.

## 2026-11-20 — ML on the MLIP (`ml-tvm`), end to end through the dashboard

- Manual bring-up on xeon3-oct-112 (2026-11-18): ML device `0000:00:10.0` (`177d:a092`) bound to
  vfio-pci through sysfs (the board's `/usr/bin/dpdk-devbind.py` is Ubuntu DPDK 21.11, older than
  DPDK's ML device support, and rejects it), two 512 MB hugepages added beside nginx-tls's,
  `dpdk-test-mldev` (DPDK 25.11, static) with firmware `mlip-fw-0.1.24.11-7f268f876`. Marvell's
  shipped models: ResNet50 FP16 5.72 ms / 174 inf/s, output bit-identical to the shipped
  reference; INT8 2.45 ms / 408 inf/s; LUCID (DDoS) FP16/INT8 2.2 us / ~453k inf/s with a
  placeholder input (speed only: no reference I/O ships for it).
- Code: `9134632` (use case, playbooks, smoke test, exporter `--app ml`, DPU-side verify,
  `verify_clean` residue), `c736d4b` and `f9ac36b` (two bugs found on the board:
  dpdk-test-mldev colours its verdict even into files; Ansible's shell is dash).
- Playbooks on the board by hand (2026-11-18): deploy, a second deploy changes nothing, cleanup
  returns the board to the pre-deploy snapshot.
- Through the dashboard (2026-11-20), `DAOLAB_DEPLOYABLE=...,ml-tvm scripts/run/showcase.sh`:
  alice's reservation went active (`ml_up 1`, `ml_last_smoke_ok 1`); as `lab` she ran ResNet50
  INT8 (2.45 ms, 408 inf/s, `Result: Success`); End now left only PIDs in the board snapshot
  diff, nginx-tls untouched throughout. `/home/lab` kept her files: the home policy is `keep`
  until `DAOLAB_SNAPSHOTS` (B-108).
- Open: B-110 must decide how a restore treats the ML device (`snapshot_bdfs` lists it; a
  snapshot records no hugepages); ML outputs are root-owned (users run with sudo), so the
  snapshot tar/wipe must run as root; the guide's own compile-on-host flow (TVM/MMLC, MNIST)
  needs an x86 build machine.
- (24 Nov: superseded. Devices live in the snapshot profile daolab-profile/1, never
  setups.snapshot_bdfs, per DDL v4.1 R-6; snapshots are switched by setups.snapshot_enabled.)

## 2026-11-17 — the TLS proxy use case, without SDP

- Wired as DAO_Setups TLS_Proxy_ansible "Setup 2" (verified live 2026-09-05): client VM on an E810
  VF -> HTTPS to nginx on the DPU's enP2p4s0 (10.65.0.190, CPT offload) -> `/test/` over the
  management network to the backend VM's HTTP :80 (`mistakes.md` Q10). Code and tests: `e4b859b`.
- On the board (B-102), reservation 4 (alice), stack started with
  `DAOLAB_DEPLOYABLE=vpp,smartnic,tls-proxy-nginx DAOLAB_DEPLOY_VMS=true`: the deploy succeeded on
  attempt 1 (20 steps, `verify ok`: 100B/1KB/100KB/1MB/4MB, 200 and the exact sizes, through the
  proxy), provisioning to ready in about 3.5 min, backend 10.68.1.0 and client 10.68.1.1. Live:
  `proxy_pass http://10.68.1.0;`, two workers; from the client VM
  `curl -sk https://10.65.0.190/test/1MB.html` gave `200 1048576`; the health probe re-ran `verify`
  and succeeded (the verdict stayed unknown: the telemetry stack was off). End: released in about
  40 s, XO `[]`, `proxy_pass http://10.68.0.194;`, nginx-tls active, 2 hugepages, 24 CPT VFs on
  vfio-pci, `https 200`.
- `544a2bc` made it deployable by default in `scripts/run/showcase.sh`.
- That run left `/opt/async_nginx.conf.daolab-rest` behind (cleanup restored it but kept it), so a
  later hand edit of the resting config would have been undone by the next cleanup; cleanup now
  drops the copy once nginx-tls is back up on it (`mistakes.md` Q11); proven on reservation 5.
- With the telemetry stack on (reservation 6, Jaeger trace `a1f7f3c9`): `vms_up`, `ssh_reachable`
  and `backend_up` passed, `https_ok` failed: the client agent's httpcheck reused its connection,
  which the async CPT engine never answers (`mistakes.md` Q12). With `Connection: close` on the
  check (patched on the live VM, then in the agent template) the reservation went `healthy` with
  all four checks passing.
- Reservation 7, with `4775164` and no hand patch: the deploy wrote `Connection: close` into the
  client agent's config and the reservation went `healthy`, all four checks passing. Its attempt 1
  failed on the client VM's agent download (`Temporary failure in name resolution` just after
  boot); the engine's retry succeeded, and the download now retries itself (`mistakes.md` Q13).

## 2026-11-17 — nginx-tls back at rest; resting hugepage count is 2

- nginx-tls had failed at rest since the 2026-10-17 reboot (`mistakes.md` Q9): no CPT VFs. Rebuilt
  on the board with the vendor script (24 VFs on vfio-pci): `CPT HW Offload Configured!!!`, one
  worker, `https 200` from the DPU.
- Its CPT engine maps two 512 MB pages and dies with one (`rte_errno=12`); it never reserves them
  itself. `ea4e733` set the count to 0 and `a6aa0e8` to 1 before restarting it; cleanup and
  reconcile now set it to 2 (`daolab_hugepages_baseline`) and clear engine files on both hugetlbfs
  mounts (`/dev/hugepages`, `/mnt/huge`). Board after: 512 MB 2 reserved / 0 free, 2 MB 0.

## 2026-11-15 — DPU hugepages given back

- The board had six 512 MB hugepages (3 GB) reserved since SmartNIC's last run, one of them held
  by a file a failed nginx-tls engine start left (`e_cpt_engine82558map_0`, no process mapping it;
  first blamed on VPP); nothing reserves any at boot. `ea4e733`: cleanup (VPP and SmartNIC) and force-clean remove unmapped hugepage files and
  set the 512 MB count back to the baseline (0); `verify_clean` reports leftovers as
  `dpu_hugepages:<n>`.
- On the board: VPP reserves 2 itself and runs healthy from 0 (it never depended on the leak),
  End now -> 0; SmartNIC reserves 6 -> its cleanup (`release_hugepages`) -> 0, no files, clean.

## 2026-11-14 — B-86 on the real lab

- **The run** (reservation 5, alice): one click on `vpp` → lease → VPP on xeon3-oct-112 → sink
  and tgen through XO → the OTel agent on the DPU and both VMs → `verify ok: received = 4 (== 4)`
  → ready → **healthy** (`vms_up`, `ssh_reachable`, `dpu_app`, `datapath`) → End now → cleanup
  clean → released. Jaeger trace `898db8a9` (daolab-engine + daolab-ansible, 287 spans); demo
  recorded. Bob being refused was not shown live; the mock-runner test covers it.
- **Fixed on the way**, each found only once telemetry ran on hardware:
  - `156c8ab` — the VM template has no OTel agent; the deploy now installs and starts it on every
    VM after boot. The central collector is pinned to 0.160.0 (0.115.0 does not exist).
  - `df16daa` — the agent config (2228 bytes as base64) was over xenstore's `quota-maxsize` (2048),
    so `VM.start` failed with `Xs_protocol.Error("E2BIG")` and left the VM paused; it is written
    over SSH instead. A failed or paused VM now stops the deploy with its own error.
  - `ee82a6e` — the 0.160 collector's remote-write stores `tcpcheck_status_ratio` and
    `vpp_interface_rx_packets_total`; the health rules read those names.
  - `1e09ae9` — the freshness query `timestamp({…})` failed on series that differ only by name;
    it reads `timestamp(up{…})`.
- Then: the two dashboards keep their tokens under their own keys (the shared key had the user
  page deploy as dev-admin), and `daolab-xo` exits 3 on a 404.

## 2026-11-01 … 2026-11-04 — P7 (Akshay)

- B-93 VMs through Xen Orchestra (`85377e3`); B-92 the real lab in the inventory (`d1335ef`);
  B-96 a DPU-only functional gate and a playbook timeout (`ec768e5`); B-97 `/internal/vm-ip`
  takes only the leased address, arping before use (`072451b`); B-99 SmartNIC on the real board
  (`3cc37fb`, launch fix `3a5de69`); B-100 password-mode login verified on the board (2026-11-03).
- B-94 `failed` is terminal, not held (`4190966`); B-95 `verify` checks exit code and parsed
  numbers, TLS gates (`953ffda`); B-98 docs folded into plan/09 (`4082745`); B-101 CI, nightly DB
  backup, token expiry (`f0cbc1a`).

## 2026-10-23

- **Merged `origin/rama`** (`21961c6`), kram2006's three commits of 2026-10-16:
  - `DELETE /reservations/{id}` now cancels a queued booking only; a live slot ends with
    `POST …/cleanup`.
  - A state-aware redeploy gate.
  - The `dev.sh` Ctrl-C fix.
  - plan/10 statuses, now reconciled with the merged tree (59 done).

  Conflicts and how they were resolved are in the merge commit message.
- **Plan audit re-checked** (`f2c633e`). All 124 findings in `mistakes.md` now carry their status
  on `rama`:

  | Status | Count |
  |---|---|
  | Fixed | 31 |
  | Partial | 45 |
  | Open | 39 |
  | Obsolete | 2 |
  | Settled | 2 |
  | Audit itself wrong | 5 |

  The audit's own errors are corrected, and six new findings (P1–P6) are recorded. P1 is a
  severity-1 race: a booking can deploy over a failed reservation whose cleanup is still pending.
- **Showcase on the real board** (`565b8ec`):
  - `scripts/run/showcase.sh` runs the real lab with VPP as the only deployable use case
    (`DAOLAB_DEPLOYABLE`), DPU only.
  - The dashboard shows the DPU credentials: host `10.68.0.190`, username `lab`, key or password,
    and the ssh command.
  - The admin page has a per-reservation detail: jobs, steps, timings and the playbook log.

  Rehearsed in a browser on xeon3-oct-112:
  - Deploy reached ready in 73 s, first attempt.
  - `ssh lab@10.68.0.190` worked with the user's key; VPP `eth0` was up with 10.65.0.192/24.
  - End now reached released in 42 s. The board went back on nginx-tls, with port `0002:04:00.0`
    back on `rvu_nicpf`, and the `lab` login refused afterwards.
- **Xen Orchestra in a container** (`21a9ba8`). `scripts/run/xo.sh` runs the community image
  5.211.1 on `https://127.0.0.1:8443/`; the pools are added in its UI. This is the start of B-93.
- **Fixes:**
  - The exporter unit started only on the second attempt (`trim_blocks`), `8ffb2ad`.
  - The engine could not be stopped after its first playbook, because ansible-runner kept the
    SIGTERM handler; a fresh DB also appended to old job logs. Both fixed in `28ebb8c`.
  - Tests read a developer's `.env`, `bf48514`.
  - `add-user --rotate` deleted the user's reservations, `7c82a3d`.
- **Docs:** plan/02 and plan/08 cover every setting (40) and the new endpoints; README has the
  launchers, status and pending work.

## 2026-10-16

- **First real deploys from the dashboard on xeon3-oct-112** (VPP, Akshay's runbook
  `VPP_ansible/` wrapped by `playbooks/apps/dao-vpp`). The board turned up four faults, each fixed
  and covered by a test:
  - The engine could not find `ansible-playbook` without the venv on PATH (`7854edb`).
  - SSH pipelining made `vppctl` exit 1 silently, and VPP runs as `vpp_main`, so `pgrep -x vpp`
    missed it and retries started extra VPPs (`b1931de`).
  - The live port's driver override is now pinned first, and a bad sshd drop-in is never left
    behind (`074e6f0`).
  - `dao-test`'s sudo password goes through a file, never the chat or a log
    (`DAOLAB_BECOME_PASSWORD_FILE`, `3a7939b`).
- **Deploy access** (`67ce842`, `fc72dcf`). One-click Deploy with the user's SSH key or a
  generated password on the DPU's `lab` login. Keys carry an sshd `expiry-time` at the slot end,
  and access is revoked first at cleanup.
- **Real lab addressing** (`678d5e8`). The DPU is static at 10.68.0.190; VMs lease from
  10.68.1.0–10.68.2.200.
- **P6 tasks done:**
  - B-73 orphan sweep (`80a6162`) and B-74 force-clean (`a0a39f8`).
  - B-63 Ansible OTel callback (`cc3d629`) and B-83 otel agent (`6151e55`).
  - B-82 cleanup (`67ce842`), B-85 bring-up playbook (`d09cb71`), B-91 ops runbook (`8e2c4ab`).
  - B-90 doc fold of plan/02–05 (`54626d0`).
  - B-80 / B-81 / B-84 deploy + ansible runner, merged from `akshay` (`9c25529`).
  - B-86 end to end on the mock runner, merged from `akshay` (`bf93497`).
- **P3–P5 tasks done:**
  - B-42 lease endpoints (`5a03b24`), B-44 mock leases (`fb8aa4b`).
  - B-51 authz keys (`eefdf10`), B-52 `daolab-keys` (`773143d`).
  - B-66 health endpoints (`e0ccf47`).
  - B-41, B-50, B-62, B-65, B-67 and B-70–72, merged from `akshay` (`a3dfa2f`).

## 2026-10-15

- **P0–P2 and the first P5 tasks** (Rama: kram2006; Akshay):
  - Foundations: B-01 config (`a57a8a7`), B-04 inventory/setup (`ff9acbf`), B-05 use cases
    (`61de526`), B-18 setup availability (`1e062b5`).
  - Booking: B-10…B-13 (`7c369f5`, `68248d5`, `cc620d9`, `5a052b6`).
  - IPAM: B-40 (`520ebaf`).
  - Jobs and engine: B-20 jobs (`8466b70`), B-21 states (`c841000`), B-22/B-23 runner + engine
    (merges `1055eb6`, `7937eb2`), B-25 retries (`0bd072c`), B-27/B-28/B-29 endpoints (`0fa4960`,
    `6e802de`, `8065f28`), B-30 one-command dev stack (`a681b32`).
  - Access: B-53 session kill (`4bd6b4c`).
  - Telemetry: B-60/B-61 OTel stack + SDK (`abf65fc`, `83b4f4c`), B-64 health rules (`24177e1`),
    B-68 mock telemetry (`8ecbc13`).
