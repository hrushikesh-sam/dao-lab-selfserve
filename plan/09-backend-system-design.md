# Backend system design — one-click deploy, cleanup, health

Part of the daolab implementation plan — see [README.md](README.md) for the doc map.

This document is the backend blueprint for the dashboard. It covers the authenticated API that
`user.html` and `admin.html` call, and the three procedures (**deploy**, **cleanup**,
**health**) that act on one user's deployment. It also covers slot exclusivity on the single
testbed, IP leasing, DPU access control, and OpenTelemetry-based health. It refines
[02-backend-api.md](02-backend-api.md), [03-scheduler.md](03-scheduler.md),
[04-lifecycle-engine.md](04-lifecycle-engine.md) and [05-provisioning.md](05-provisioning.md).
Where it differs from them, the differences are listed in
[Changes to earlier plan docs](#changes-to-earlier-plan-docs).

The database is only sketched here: entities and their key constraints, not DDL. Section 11
names every table of the current schema (v14); the DDL is `service/schema.sql` (the frozen
baseline) plus the numbered migrations in `service/migrations.py`.

---

## 1. Goals and non-goals

| Goal | How it is met |
|---|---|
| Deploying any setup takes one click | `POST /reservations {usecase}` places the reservation, and the engine runs a single `deploy.yml` with no further user input |
| One click books the next free slot; the user can still customise | `mode: asap` (default) books the earliest free slot; `mode: at` takes a user-chosen start and length |
| Conflicting reservations are blocked | `mode: at` overlaps are rejected with `409 slot_conflict` and alternative slots; the overlap check runs inside one write transaction |
| A booked setup belongs to its user for the whole slot | The testbed is the unit of exclusivity, with at most one live reservation per setup per time window |
| A user can reach the DPU only during their own slot | sshd `AuthorizedKeysCommand` on the DPU asks the backend which keys are valid right now |
| Every VM has its own access | One VM per role per reservation, holding only the owner's key and a static IP leased to that reservation |
| The deploy playbook leases an IP from a range | It calls `POST /internal/leases`; allocation is atomic and unique, so no IP is ever given to two users |
| Cleanup still works when Ansible is incomplete | Cleanup runs teardown, then verifies, then reconciles. A setup with leftovers is quarantined; nothing else blocks |
| Health comes from OpenTelemetry | OTel agents on the VMs and the DPU send data to an OTel Collector, which feeds Prometheus and Jaeger; the backend evaluates the health rules declared in the use-case YAML |
| The design is easy to prototype | `DAOLAB_RUNNER=mock`, seeded test users, sqlite, and one `docker compose` file for the telemetry stack |

**Non-goals for the prototype:** SSO/OIDC (the bearer-token gate stays, with a clean swap
point), multi-testbed partitioning (the data model allows it, the scheduler doesn't use it yet),
billing and quotas beyond a simple per-user cap.

---

## 2. The testbed

```mermaid
graph LR
    subgraph TB["testbed tb-01 (single exclusive setup)"]
        subgraph TGX["tg-01-xcp · XCP-ng host 10.68.0.52 (pool xcp-ng-fxbqndvl)"]
            E810["Intel E810<br/>p0 QSFP28 · p1 QSFP28<br/>VFs via the SRIOV-E810 network"]
            VM1["role VM: client / traffic-gen<br/>E810 VF"]
            VM2["role VM: backend / sink<br/>E810 VF"]
        end
        subgraph DPX["dpu-01-xcp · XCP-ng host 10.68.0.53 (pool DAO-Agentic-Infra)"]
            SDPPF["OCTEON SDP endpoint 0000:6f:00.0<br/>(SDP VFs not created yet)"]
        end
        XO["Xen Orchestra<br/>REST API · both pools"]
        DPU["OCTEON DPU<br/>single QSFP port<br/>own mgmt port + console"]
    end
    E810 ===|"Y split cable leg A"| DPU
    E810 ===|"Y split cable leg B"| DPU
    DPU ---|"PCIe / SDP"| SDPPF
    MGMT(["lab mgmt network<br/>VM pool 10.68.1.0–10.68.2.200<br/>DPU static 10.68.0.190"])
    MGMT --- XO
    MGMT --- VM1
    MGMT --- VM2
    MGMT ---|"DPU reachable on its own"| DPU
```

- **One XCP-ng host** with the E810. Its two QSFP28 ports go through the Y cable into the DPU's
  single port, so traffic can leave on p0, cross the DPU, and come back on p1. That loop is the
  data path for all three use cases.
- **The DPU has its own management path.** It can be used on its own, for example a user who
  SSHes in to run VPP by hand. This is why DPU access needs its own gate (section 7) rather
  than relying on "the VMs are gone".
- **Every role VM is independent.** Each has its own mgmt IP from the pool, the owner's SSH
  key, and its own E810 VF.
- **All three use cases need the DPU and both E810 ports.** VPP, TLS proxy and SmartNIC are
  therefore mutually exclusive, and the whole testbed is booked as one unit. Capability
  matching ([03-scheduler.md](03-scheduler.md)) keeps working unchanged when more testbeds are
  added.

| Use case | DPU runs | Host VMs | Datapath |
|---|---|---|---|
| `vpp` | DAO VPP (DPDK on OCTEON) | traffic-gen VM (TRex/pktgen on VF p0), sink VM (VF p1) | p0 → DPU VPP → p1 |
| `tls-proxy-nginx` | NGINX + CPT crypto offload | client VM (h2load, VF p0), backend VM (HTTP, VF p1) | client → DPU TLS terminate → backend |
| `smartnic` | DAO SmartNIC/virtio offload app | host VM using the offloaded interface, traffic-gen VM | traffic-gen → DPU offload → host VM |

Each use case is still one `usecases/*.yml` file (roles, `requires`, `hw_class`, and the new
`health:` block from section 8), so adding a use case requires no code change.

---

## 3. Architecture

```mermaid
graph TD
    subgraph FE["Frontend (static, served by the API)"]
        UH["user.html<br/>Deploy now · Customise · My deployments<br/>health badge · Cleanup"]
        AH["admin.html<br/>timeline · quarantine · force-clean"]
    end

    subgraph BE["Backend: service/ (FastAPI + engine, one DB)"]
        AUTH["auth layer<br/>Bearer token → user (OIDC later)"]
        API["api.py<br/>/reservations · /availability<br/>/reservations/{id}/cleanup · /health · /events"]
        SCH["scheduler.py (pure)<br/>asap: earliest fit<br/>at: strict overlap check"]
        IPAM["ipam.py<br/>atomic lease / release / quarantine"]
        ACL["access.py<br/>who may log into which host, right now"]
        ENG["engine.py (tick loop)<br/>jobs: deploy · cleanup · health_probe<br/>reconcile · restore<br/>single-flight per setup"]
        RUN["runner.py<br/>ansible-runner | mock"]
        REC["reconciler<br/>verify-clean · orphan sweep"]
        HEV["health.py<br/>evaluates YAML rules against PromQL"]
        DB[("DB: sqlite (WAL) → Postgres later")]
    end

    subgraph OBS["Telemetry stack (docker compose)"]
        COL["OTel Collector<br/>otlp · httpcheck · tcpcheck · prometheus rx"]
        PROM[("Prometheus")]
        JAE[("Jaeger")]
    end

    subgraph LAB["Testbed tb-01"]
        PB["playbooks/deploy.yml<br/>playbooks/cleanup.yml"]
        XCP["Xen Orchestra · tg-01-xcp + dpu-01-xcp (XCP-ng)"]
        VMS["role VMs<br/>otelcol agent"]
        DPU["DPU<br/>otelcol agent · sshd AuthorizedKeysCommand"]
    end

    UH & AH -->|"Bearer · JSON"| AUTH --> API
    API --> SCH & IPAM & ACL & HEV
    API --> DB
    ENG --> DB
    ENG --> RUN --> PB
    ENG --> REC
    PB -->|"xe / ssh"| XCP & DPU
    XCP --> VMS
    PB -.->|"POST /internal/leases<br/>POST /internal/vm-ip<br/>X-Daolab-Secret"| API
    DPU -.->|"GET /internal/authz/keys"| ACL
    VMS & DPU -->|"OTLP"| COL
    COL -->|"probes"| VMS & DPU
    COL --> PROM & JAE
    API & ENG & PB -->|"OTLP traces (one trace per job)"| COL
    HEV -->|"PromQL"| PROM
```

**Processes:** the API (uvicorn), the engine (`python -m service.engine --loop`), and the
telemetry stack, which is optional and can be left off when running with the mock runner.
There are no queues and no extra services: a **job** is a DB row, and the engine is the only
thing that runs playbooks.

**Why procedures are jobs and not synchronous calls:** a deploy takes minutes, cleanup can need
retries, and both must survive an API restart. Every procedure therefore becomes a job with a
state and an OTel `trace_id`. The API answers `202 Accepted` with the job, and the dashboard
polls or streams its progress.

---

## 4. API surface for the dashboard

Every endpoint needs `Authorization: Bearer <token>`. `owner` means the reservation's user;
admins pass every owner check.

| Method · path | Who | Purpose | Notes |
|---|---|---|---|
| `GET /whoami` | any | identity + role | unchanged |
| `GET /usecases` | any | catalog cards with `next_free_at` | unchanged; feeds the **Deploy now** label ("starts at 14:00") |
| `GET /availability?usecase=&from=&to=` | any | busy windows for the date picker (the gaps are the free ones) | busy windows show the owner only to admins |
| `POST /reservations` | any | **one-click deploy** or customised booking | body below → `201` with the reservation (its deploy job appears in `job` once the engine starts it) |
| `GET /reservations` · `/{id}` | owner | state, VMs, IPs, ssh lines, DPU access line, health summary | `?all=1` admin |
| `POST /reservations/{id}/redeploy` | owner | re-run `deploy.yml` (idempotent) inside the slot | `409` outside the slot |
| `POST /reservations/{id}/cleanup` | owner | end early: teardown + verify + release | `202` + cleanup job |
| `DELETE /reservations/{id}` | owner | cancel a `queued` booking | any other state `409` (a live slot ends with `/cleanup`) |
| `GET /reservations/{id}/health` | owner | latest health verdict + per-check detail | read-only, from Prometheus (section 8) |
| `POST /reservations/{id}/health/probe` | owner | on-demand active check | `202` + health-probe job |
| `GET /reservations/{id}/events` | owner | SSE stream of job steps and state changes | the dashboard progress bar; falls back to polling |
| `GET /jobs/{id}` | owner | job state, steps, `trace_id`, log tail | links to the Jaeger trace |
| `POST /admin/setups/{name}/force-clean` | admin | run the reconciler + clear quarantine | audit-logged |
| `POST /internal/leases` | playbook | lease an IP for `{reservation_id, role}` | `X-Daolab-Secret`; idempotent |
| `POST /internal/vm-ip` | playbook | confirm a VM is up on its IP | existing callback |
| `GET /internal/authz/keys?host=&login=` | DPU/VM sshd | keys valid **now** for that host | plain-text `authorized_keys` output |

**`POST /reservations` body:**

```jsonc
// one click: the "Deploy now" button sends only this
{ "usecase": "vpp" }

// customised booking
{ "usecase": "tls-proxy-nginx", "mode": "at", "start_at": "2026-10-20T09:00:00Z", "hours": 3 }

// how the owner logs in (the Deploy dialog): their SSH key, or "" for a generated password
{ "usecase": "vpp", "ssh_pubkey": "ssh-ed25519 AAAA… alice@laptop" }
```

*As built:* `ssh_pubkey` absent = the user's registered key; empty = a random 16-character
password. The reservation then carries `access`: `ssh lab@<the DPU's static address>` and the
key's type / comment or the password (shown to the owner only, only while the slot is live).

- `mode` defaults to `asap` and `hours` defaults to `DAOLAB_DEFAULT_HOURS`.
- **asap:** the scheduler returns the earliest free slot on a capable setup, and the booking
  always succeeds unless the horizon is full.
- **at:** the scheduler checks exactly that window. If it overlaps anything, it returns
  `409 slot_conflict` with `detail.alternatives` (the next three free starts of the same
  length), which the dashboard shows as one-click chips.
- Per-user caps give `409 quota_exceeded`. The prototype allows one live reservation and two
  future reservations per user, which stops one person hoarding the only testbed.

---

## 5. Scheduling: exclusivity and conflict blocking

**Unit of exclusivity:** `(setup, [start_at, end_at + turnaround))`. Each reservation blocks its
own window plus a **turnaround buffer** after it, so the next user never lands on a dirty or
half-reflashed board:

```
turnaround = cleanup_budget (DAOLAB_CLEANUP_MIN, e.g. 10)
           + reflash_lead   (DAOLAB_HW_CLASS_LEAD_MIN, only if the next booking needs another hw_class)
```

**Slot grid:** starts snap to `DAOLAB_SLOT_MIN` (e.g. 30 minutes). This keeps the date picker
simple and packs bookings back-to-back with no unusable gaps.

**Placement:**

- `asap`: earliest start at or after `now + provision_lead` on the grid, where the window plus
  turnaround is free. This is the existing slot-shift sweep.
- `at`: a single overlap test. Anything overlapping is a conflict and is rejected, never
  shifted.
- **Optimisation within the rules:** when several starts tie, prefer the one next to a booking
  with the same `hw_class`, which avoids an EBF reflash. FCFS order is never broken.

**Race safety (two users clicking at the same instant):** placement and insert happen in one
write transaction. Today that is sqlite `BEGIN IMMEDIATE`, which is already in `api.py` and
serialises writers. After the move to Postgres, a DB **exclusion constraint** on
`(setup_id, time-range)` over live states enforces it, so even a buggy code path cannot
double-book. The second request then gets `409 slot_conflict` (`at`) or the next slot (`asap`).

```mermaid
sequenceDiagram
    autonumber
    actor A as alice (user.html)
    actor B as bob (user.html)
    participant API
    participant S as scheduler (in txn)
    participant DB
    A->>API: POST /reservations {usecase: vpp, mode: at, 09:00, 2h}
    API->>S: place (BEGIN IMMEDIATE)
    S->>DB: overlap(tb-01, 09:00–11:10)? none
    S->>DB: INSERT reservation(alice, queued) + deploy job(pending)
    API-->>A: 201 {state: queued, start_at: 09:00}
    B->>API: POST /reservations {usecase: tls-proxy, mode: at, 10:00, 1h}
    API->>S: place (waits for alice's txn)
    S->>DB: overlap(tb-01, 10:00–11:10)? alice
    API-->>B: 409 slot_conflict {alternatives: [11:30, 12:00, 12:30]}
    B->>API: POST /reservations {usecase: tls-proxy} (asap)
    API-->>B: 201 {start_at: 11:30}
```

---

## 6. Deploy procedure: one click → one playbook

```mermaid
sequenceDiagram
    autonumber
    participant ENG as engine
    participant RUN as runner
    participant PB as deploy.yml
    participant API as API /internal
    participant IP as ipam
    participant XCP as XCP-ng dom0
    participant DPU
    participant COL as OTel Collector
    ENG->>ENG: tick: reservation queued and now ≥ start − lead and setup free
    ENG->>RUN: start job deploy (TRACEPARENT = job span)
    RUN->>PB: ansible-playbook deploy.yml -e reservation_id, usecase, user, ssh_pubkey
    PB->>API: POST /internal/leases {res, role} per role
    API->>IP: lease (atomic, idempotent)
    IP-->>PB: 10.68.1.x per role
    PB->>PB: ping the IP from the VM's dom0: if something answers, mark it conflict and lease another
    PB->>DPU: set hw_class if different (EBF) · start DPU app · install otel agent
    PB->>XCP: clone tpl → daolab-r<id>-<role>, VF passthrough, cloud-init(static IP, owner key, otel agent)
    PB->>API: POST /internal/vm-ip per role
    PB->>PB: verify block from usecase YAML
    PB-->>COL: one span per task (community.general.opentelemetry callback)
    RUN-->>ENG: rc=0
    ENG->>ENG: reservation → ready (→ active at start_at), DPU access window opens
```

**One playbook, `playbooks/deploy.yml`:** the four playbooks of
[05-provisioning.md](05-provisioning.md) (`dpu_prepare`, `host_vm`, `verify`, plus lease) become
**roles** inside one entry playbook. Ansible's `when:` on the use-case's `roles[*].on` decides
which ones run. The dashboard sees exactly one job.

**IP leasing (the playbook requests it; the backend owns it):**

- The pool comes from config (`DAOLAB_IP_POOL=10.68.1.0-10.68.2.200`, the lab's VM range) or,
  later, from each setup's YAML. DPUs are static (their inventory address, e.g. xeon3-oct-112 at
  10.68.0.190) and never leased.
- `POST /internal/leases {reservation_id, role}` returns the **same** IP when called again for
  the same pair, so playbook retries are safe. Otherwise it allocates the lowest IP with no
  live lease.
- A uniqueness rule on *(pool, ip) among live leases* is what guarantees "no other user gets
  that IP".
- A lease has a lifecycle: `leased → released` after cleanup is verified, or
  `leased → quarantined` when cleanup could not prove the VM is gone. Quarantined IPs are never
  re-issued until the reconciler or an admin clears them.
- VMs get the IP **statically through cloud-init**. Nothing depends on DHCP, so two VMs can
  never race for one address.

**Retries and idempotency:** unchanged from [04-lifecycle-engine.md](04-lifecycle-engine.md).
A failed deploy is re-run up to `DAOLAB_MAX_RETRIES`, and every role is skip-if-exists. If
deploy finally fails, the engine runs cleanup and marks the reservation `failed`. *As built:*
`redeploy` only replays a `ready`/`active` reservation; after `failed` the user books again.

---

## 7. Access control: VMs and the DPU

The rule is that only the slot owner can log in, and only while the slot is open. It is
enforced in multiple layers, so a missed cleanup step never leaks access.

| Layer | Mechanism | Takes effect |
|---|---|---|
| API | owner checks on every `/reservations/{id}/*` route; credentials (IPs, ssh lines) returned only to the owner | always |
| Role VMs | each VM is created for one reservation; the owner's login gets **only** the owner's key (or the generated password) via cloud-init; a separate `daolab` service login holds the backend's key for verify / probe; destroyed at cleanup | VM lifetime |
| **DPU** | *As built (dashboard Deploy):* the deploy opens the shared `lab` login (`playbooks/roles/dpu_access`) with the owner's key in a root-owned key file sshd reads for `lab` only — every key carries `expiry-time=<end_at>` — or with the generated password; the cleanup revokes both first thing, and the account expires the day after the slot. *Strict alternative (built, not installed by default):* sshd `AuthorizedKeysCommand /usr/local/bin/daolab-keys %u` calls `GET /internal/authz/keys?host=dpu-01&login=lab`, which returns the owner's key **only while** `start_at ≤ now < end_at` (sshd's `%h` is the home directory, so the host comes from the script's config) | keys: until `end_at` exactly even if cleanup fails; password: until the cleanup (or the next-day expiry) |
| Session kill | `cleanup.yml` and the engine's `end_at` transition run `loginctl terminate-user lab` / `pkill -u lab` on the DPU | at the end of the slot |
| dom0 | users never get dom0 credentials; only the backend's service key | always |

Notes:

- On the DPU everyone uses one shared login (`lab`). Isolation comes from **who** can log in
  and **when**, which keeps the prototype trivial. Per-user Unix accounts can be added later
  without changing the backend contract.
- If the backend is unreachable, `daolab-keys` returns nothing (fail-closed). Admins keep
  console access as break-glass.
- Opening the DPU window at `ready`, before `start_at`, is a config flag
  (`DAOLAB_EARLY_ACCESS`), off by default.

---

## 8. Health with OpenTelemetry

There are two signals. **Passive telemetry** comes from agents and probes and is always on.
**Active probes** run on demand through the `health/probe` job. The backend turns both into one
verdict per reservation.

```mermaid
graph LR
    subgraph Sources
        VA["role VMs<br/>otelcol agent: hostmetrics<br/>attrs: daolab.reservation · user · role · setup"]
        DA["DPU<br/>otelcol agent: hostmetrics<br/>+ VPP / NGINX app metrics"]
        PBX["deploy · cleanup · probe jobs<br/>Ansible OTel callback spans"]
        APIX["API + engine<br/>OTel SDK (FastAPI auto-instr.)"]
    end
    subgraph Collector["OTel Collector (lab)"]
        RX["receivers<br/>otlp · httpcheck · tcpcheck(ssh:22)<br/>prometheus (vpp exporter, nginx stub_status)"]
        PR["processors<br/>resource/attributes · batch"]
        EX["exporters<br/>prometheus remote-write · otlp→jaeger"]
    end
    VA & DA & PBX & APIX --> RX --> PR --> EX
    EX --> PROM[("Prometheus")] & JAE[("Jaeger")]
    PROM -->|"PromQL by daolab_reservation"| HEV["health.py"]
    HEV --> API2["GET /reservations/{id}/health"] --> UI["health badge in user.html"]
```

**Health rules are data.** They live in the use-case YAML, consistent with the design
invariants:

```yaml
# usecases/vpp.yml (excerpt)
health:
  - {name: vms_up,        promql: 'min(up{daolab_reservation="$RID"})',                       expect: "== 1"}
  - {name: ssh_reachable, promql: 'min(tcpcheck_status_ratio{daolab_reservation="$RID",port="22"})', expect: "== 1"}
  - {name: dpu_app,       promql: 'vpp_up{host="dpu-01"}',                                     expect: "== 1"}
  - {name: datapath,      promql: 'rate(vpp_interface_rx_packets_total{host="dpu-01"}[1m])',         expect: "> 0", severity: degraded}
```

For TLS proxy, the client VM's agent runs the `httpcheck` receiver against `https://<proxy_ip>/`
(the client role's `httpcheck:` in the use-case YAML, B-95) and the rule is
`httpcheck_status{http_status_class="2xx"} == 1`: the receiver emits one series per status
class, 1 only for the class the answer fell in, so a 500 from NGINX does not pass. The receiver
is now named `http_check`; `httpcheck` is kept because both pinned collectors (0.160 central,
0.160 agent) accept it. SmartNIC checks the offload app's counters.

**Verdict:** `healthy` when every check passes; `degraded` when only `severity: degraded`
checks fail; `down` when any critical check fails; `unknown` when there is no telemetry for
`DAOLAB_HEALTH_STALE_SEC` (the agent died or was never installed). The response lists every
check with its value, the time it was seen, and the deploy `trace_id`.

**Who evaluates, and when:**

- The API evaluates on `GET …/health`, with a 15-second cache.
- The engine evaluates once per tick for `active` reservations and stores the latest verdict.
  `admin.html` shows it, and a webhook fires on the change to `down`.
- `POST …/health/probe` runs the YAML's `verify` command (e.g. `h2load` or `vppctl show int`)
  as a short Ansible job. Its span and result go through the same Collector.

**Telemetry agent placement:** the agents run in the VMs and on the DPU (both are Linux and get
`otelcol-contrib` from the deploy playbook), **not** in XCP-ng dom0. Host-level XCP-ng metrics
are optional for later (an RRD exporter).

---

## 9. Cleanup that tolerates incomplete Ansible

Ansible teardown is treated as **best effort**. Correctness comes from the verify and
reconcile steps that follow it.

```mermaid
stateDiagram-v2
    [*] --> teardown: end_at reached · user Cleanup · deploy failed
    teardown --> verify: cleanup.yml done (rc ignored after retries)
    verify --> released: no residue → release IP leases · setup free
    verify --> reconcile: residue found
    reconcile --> verify: destroy leftovers directly (xe vm-uninstall, stop DPU app, unbind VFs)
    reconcile --> quarantined: residue survives N attempts
    quarantined --> released: admin force-clean / reconciler later succeeds
    released --> [*]
```

**What "verify" checks.** Each check is a direct query, not an Ansible result:

1. No XCP-ng VM whose name or tag is `daolab-r<id>-*` (`xe vm-list tags:contains=daolab-r<id>`).
2. Every E810 VF used by the reservation is back to `pci-assignable`.
3. No user sessions on the DPU; the use-case app is stopped (the `hw_class` is kept, per the
   invariants).
4. Every leased IP fails to answer ping or ARP, so its lease can be released. Otherwise the
   lease is quarantined.

**Quarantine** marks the *setup* as unavailable. The scheduler stops starting new deploys on it
(queued bookings wait, and their owners see "testbed being cleaned"), `admin.html` shows a red
banner with the residue list, and an admin can run `force-clean`.

**Orphan sweep:** every engine tick, any `daolab-r*` VM or live lease whose reservation is in a
terminal state is cleaned up. This also catches residue from crashes and manual runs.

**DPU access is revoked at `end_at` whatever cleanup does** (section 7), so a stuck cleanup can
never extend someone's access.

---

## 10. State model

```mermaid
stateDiagram-v2
    [*] --> queued: POST /reservations (slot booked)
    queued --> provisioning: engine · start − lead · setup not quarantined
    queued --> released: DELETE
    provisioning --> ready: deploy job ok
    provisioning --> failed: retries exhausted (cleanup runs)
    ready --> active: start_at
    active --> cleaning: end_at · user Cleanup
    ready --> cleaning: user Cleanup
    cleaning --> released: verify clean
    cleaning --> quarantined: residue persists
    quarantined --> released: reconcile / force-clean
    failed --> released: cleanup verified (slot stays visible as failed)
```

The reservation states are exactly the eight of `models.RESERVATION_STATES` and the
`reservations.state` CHECK: `queued`, `provisioning`, `ready`, `active`, `cleaning`,
`quarantined`, `released` and `failed`. `released` and `failed` are terminal, and
`models.RESERVATION_TRANSITIONS` is the diagram above, edge for edge.

Jobs have their own small lifecycle (`pending → running → succeeded | failed`), with an
`attempt` counter and `trace_id`; a retry is a new job row. The job kinds are those of
`models.JOB_KINDS` and the `jobs.kind` CHECK: `deploy`, `cleanup`, `health_probe`, `reconcile`
and, since schema v14, `restore` (section 14). **Single-flight per setup:** the engine never
runs two mutating jobs (`models.MUTATING_JOB_KINDS`: `deploy`, `cleanup`, `reconcile`,
`restore`) against the same setup at once. `health_probe` jobs are read-only and exempt.

---

## 11. Data model hints (not a schema)

Every table of schema v14, as `daolab init` leaves a new DB (`service/schema.sql` + migrations
1-14; `sqlite_sequence` is SQLite's own). Every row also has `created_at` / `updated_at`.

| Table | Holds | Key rule |
|---|---|---|
| `users` | username, role (user/admin), token hash, SSH public key, enabled, `token_expires_at` | token stored hashed (SHA-256); a NULL expiry never expires |
| `pools` | an XCP-ng pool's name | created by `daolab sync` from the setup YAML |
| `setups` | testbed: capabilities, links, diagram; `availability` (`available` / `quarantined` / `maintenance`); `snapshot_enabled` (admin-set, never synced) | anything but `available` stops new deploys from starting; booking still places slots |
| `resources` | a setup's members: kind (dpu/gpu/nic/compute), capabilities, XCP-ng host, the DPU's live `hw_class`, management `address` | unique per (setup, name); `hw_class` written only by the engine |
| `usecases` | the catalog: requires, `hw_class`, roles, verify, `health` rules, YAML path (NULL = planned, `builtin` = diy) | exact mirror of the YAML, written by `daolab init` / `daolab sync` |
| `reservations` | user, use case, setup, window, state (section 10), mode (asap/at), turnaround, `ssh_pubkey` / `access_password` (the owner's login), `save_snapshot` | **no two live reservations on one setup overlap** (txn today, exclusion constraint on Postgres) |
| `vms` | reservation, role, host, template, VM name, IP | name `daolab-r<id>-<role>`; one row per (reservation, role) |
| `jobs` | reservation, kind (`deploy` / `cleanup` / `health_probe` / `reconcile` / `restore`), state, attempt, trace_id, log path, steps, `snapshot_id` | one running mutating job per setup |
| `ip_pools` / `ip_leases` | range; lease (ip, reservation, role, state `leased` / `released` / `quarantined`) | **(pool, ip) unique among live leases**; (reservation, role) unique among `leased` rows, so a re-lease is idempotent |
| `health_snapshots` | reservation, verdict (`healthy` / `degraded` / `down` / `unknown`), per-check results, evaluated_at, changed_at | one row per reservation, overwritten in place |
| `audit_events` | who did what (deploy, cleanup, force-clean, admin overrides, snapshot and key actions) | append-only |
| `keys` | a user's age X25519 public recipient and its fingerprint; state `pending` → `active` (activated by an admin who is not the key's owner) → `retired` or `revoked` | at most one `active` and one `pending` key per user; never any private key |
| `key_challenges` | single-use challenges sealed to a key, for `rotate`, `delete`, `cancel_delete` or `discard_home` | only the nonce's SHA-256 is stored; 10-minute expiry; consumed once (compare-and-set) |
| `admin_approvals` | two-admin actions `lost_key_reset`, `tripwire_accept`, `tripwire_rebaseline`, `home_discard`; state `pending` / `approved` / `rejected` / `cancelled`; `execute_after` (end of a 24 h hold), `executed_at` | the deciding admin is not the requester; at most one open approval per (action, target) |
| `snapshots` | one saved home: `public_id` (32 lowercase hex; the three file names derive from it), owner, setup, source reservation, the key its `key.age` is wrapped to; state `capturing` / `saved` / `failed`; hold columns `delete_after`, `delete_requested_by`, `hold_approval_id` | file paths are never stored; only `saved` rows can be held; held rows are never pruned (section 14) |

DPU access grants are **derived** from reservations + time, not stored. That removes a whole
class of "forgot to revoke" bugs.

---

## 12. Dashboard behaviour this backend supports

| UI element (`user.html`) | Backend call | Behaviour |
|---|---|---|
| **Deploy now** on each use-case card | `POST /reservations {usecase}` | label from `next_free_at` ("Deploy · starts 14:00"); card switches to progress |
| **Customise ▸** (date + hours) | `GET /availability` then `POST … mode: at` | busy slots greyed out; a conflict shows the alternative chips |
| Progress bar | `GET /reservations/{id}/events` (SSE) | steps such as lease IP → DPU app → VMs → verify, each linked to its span |
| Access panel | `GET /reservations/{id}` | ssh line per VM + `ssh lab@<dpu-ip>` (active only during the slot) |
| Health badge | `GET …/health` every 30 s | green / amber / red / grey, with an expandable check list; **Re-check** → `POST …/health/probe` |
| **Cleanup** | `POST …/cleanup` | confirm dialog; the card shows "cleaning" until released |
| Admin timeline | `GET /setups`, `GET /reservations?all=1` | holds, queue, quarantine banner, **Force clean** |

### Dashboard session and browser hardening decision (AUD-10, 15 Dec 2026)

Decision: keep the built-in bearer-token gate as shipped — the pasted token stays in
`localStorage` and is sent in `Authorization` — and keep CSP Report-Only, not enforced. No
dashboard or API code changes are made by this decision; revisit it after the board run.

Threat model: the token is a bearer credential, so any script running on the dashboard origin can
read it from `localStorage`; a token that survives a tab or browser restart also survives later
use of that browser profile. The dashboards are lab-only, API-only static pages: the API stores
only `token_hash`, sends the token in a header rather than a cookie (so there is no ambient
credential for CSRF), and clears the local token on a `401`. Treat the browser profile as a
credential store: use a dedicated profile on a trusted machine, revoke exposed tokens with
`daolab revoke-token`, and keep `DAOLAB_TOKEN_TTL_DAYS` short where tokens are shared. Moving the
token to `sessionStorage` would reduce persistence but not XSS exposure; an HttpOnly cookie plus
CSRF needs a server-side login/session, which the two single-file views deliberately do not have.

CSP stays Report-Only because both pages carry inline JS/CSS and load mermaid from a pinned CDN;
an enforced policy would block them today. Revisit after the board run: externalise the inline
assets, keep mermaid pinned/self-hosted, switch to an enforced nonce/hash policy, and decide
whether defensive headers and rate limiting belong in the app or the lab reverse proxy. Report
only violations until then; do not treat the header as an XSS mitigation.

---

## 13. Prototype plan with test users

**Seeded test users** (`scripts/run/dev.sh` extended to create them; tokens printed at start):
`alice` and `bob` (role user, dev SSH key) and `dev-admin` (admin).

**`DAOLAB_RUNNER=mock`** swaps `runner.py` for a fake that sleeps through each step, calls the
real `/internal/leases` and `/internal/vm-ip`, emits OTel spans, and writes fake metrics. The
whole flow (booking, conflicts, IP exclusivity, DPU key window, cleanup, quarantine) can then be
demonstrated on a laptop with no testbed. `DAOLAB_MOCK_FAIL=cleanup` forces residue so the
quarantine path can be exercised.

**Telemetry stack:** `deploy/otel/docker-compose.yml` runs `otelcol-contrib`, `prometheus` and
`jaeger`. With `DAOLAB_OTEL_ENDPOINT` unset, the backend skips tracing and health falls back to
the probe job only.

| Step | Deliverable | Demo |
|---|---|---|
| P1 | `mode` + strict overlap + turnaround + `/availability` | alice books 09:00; bob's 10:00 gets 409 with alternatives |
| P2 | jobs + `/cleanup` + SSE + mock runner | one-click deploy → ready in about 30 s (mock); cleanup → released |
| P3 | `ipam` + `/internal/leases` | two concurrent deploys never share an IP; quarantine keeps an IP blocked |
| P4 | `/internal/authz/keys` + `daolab-keys` script | on a test VM acting as "DPU": alice's key works only in her slot |
| P5 | OTel SDK + Collector + `health.py` + YAML `health:` | badge goes red when the mock agent stops |
| P6 | real `deploy.yml` / `cleanup.yml` on tb-01, VPP first | one click → real VPP datapath, health green |

---

## 14. Snapshots, keys and two-admin approvals (schema v14)

Phase 8 lets a user keep their DPU home between bookings. On a setup with
`snapshot_enabled = 1`, the cleanup job first saves the home of a booking with
`save_snapshot = 1` whose owner has an active key, as an age-encrypted snapshot whose `key.age`
only the owner's key can unwrap. It wipes the home only once the snapshot is `saved` (or the
home is still the skeleton). Otherwise the home is kept and the setup is quarantined
(`home:lab`). A `restore` job puts a snapshot back into a later slot (`daolab restore`). With
`snapshot_enabled = 0` none of this runs. The tables are in section 11; the signed-off DDL and its decisions are
[design/p8-impl/B-104-DDL.md](design/p8-impl/B-104-DDL.md), the Phase 8 task table is
[design/p8-gate-review/snapshot-design.md](design/p8-gate-review/snapshot-design.md) §8, and the
tripwire that runs after every cleanup is described in
[deploy/tripwire/README.md](../deploy/tripwire/README.md).

- **Keys:** `daolab key init` makes the identity on the user's own machine and enrolls only its
  public recipient (`pending`); an admin who is not the owner activates it. The identity never
  reaches the controller.
- **Approvals:** `lost_key_reset`, `tripwire_accept`, `tripwire_rebaseline` and `home_discard`
  need two different admins. A `lost_key_reset` or `home_discard` approval then waits out a
  24 h hold (`execute_after`) before the engine executes it, once (`executed_at`).
- **Holds:** a snapshot is deleted after a 24 h hold, placed by its owner (`daolab snapshot
  delete`, cancelled with `daolab snapshot cancel-delete`) or by an approved `lost_key_reset`
  (`hold_approval_id`; the owner cancels it with `daolab approvals cancel`). The routine delete
  sweep handles only holds with no approval; approval holds go only through that approval.

### Lost-key reset: files first, then the row (AUD-09)

When a user loses their key, two admins approve a `lost_key_reset` for `key:<id>`. The approval
holds every `saved`, unheld snapshot of that key for 24 h (`service/approvals.py`
`_lost_key_reset_effect`). When the hold is over, the engine deletes them:

1. Every tick, after the jobs and the ticket sweep, the engine calls `keys.execute_due_resets`
   (`service/engine.py` `_execute_due_resets`).
2. **One transaction covers every reset due in that tick.** For each one: a compare-and-set
   marks the approval executed; the key goes `active` → `revoked` (a key that is no longer
   `active` is only audited as `key_reset_noop`, and nothing is deleted); then every snapshot of
   that key, in any state and under any hold, goes through `snapshot_holds.delete_snapshot`:
   **its three files first** (`<public_id>.age`, `<public_id>.key.age`, `<public_id>.hdr.json`),
   **then its row**, then a `snapshot_delete` audit event. A `key_reset_execute` audit event and
   the commit end it.
3. **A missing file is fine:** `FileNotFoundError` counts as already deleted. Any other failure
   to delete a file (permissions, a directory in its place, an I/O error) raises, and the whole
   transaction rolls back: the key is still `active`, no approval of that tick is executed, and
   every row is back. The engine logs `key reset step failed: <error class>` (no names or
   paths) and the rest of the tick goes on.
4. **The next tick converges.** Files deleted before the failure stay deleted, so their rows
   point at missing files until the next tick runs the reset again; it skips what is gone and
   deletes the rest. In the DB a reset is all or nothing: either the key is revoked and every
   one of its snapshot rows is gone, or nothing changed.

**Rejected: the reverse order** (commit the revoke and the row deletions, then delete the
files). After a crash or a failed delete between the two steps, encrypted payloads would stay on
disk with no row pointing at them, so nothing would ever find them to delete them. A retry that
finds a file already gone is harmless; an encrypted file nobody can find is not (`AUDIT_REPORT.md`
H-6b).

The routine sweep (`service/engine.py` `_delete_due_snapshots`: expired own holds and failed
captures) deletes in the same order, but gives each row its own savepoint, so one row that
fails is rolled back alone and retried on the next tick.

Tests: `tests/test_engine_wiring.py::test_a_reset_that_cannot_delete_a_file_is_rolled_back_and_retried`,
`tests/test_keys.py::test_execute_due_resets_rolls_back_everything_if_a_callback_fails`,
`tests/test_snapshots.py::test_delete_snapshot_removes_files_then_row_then_audits_inside_the_callers_txn`.

---

## Changes to earlier plan docs

These decisions supersede the named sections and should be folded back into those docs when
P1–P3 land:

- **[03-scheduler.md](03-scheduler.md):** slot-shift stays for `asap` only. Explicit
  `mode: at` requests are **rejected on conflict** (`409 slot_conflict`) instead of being
  shifted. A turnaround buffer and a slot grid are added.
- **[02-backend-api.md](02-backend-api.md):** adds `mode`, `/availability`, `/cleanup`,
  `/health`, `/health/probe`, `/events`, `/jobs/{id}`, `/internal/leases`,
  `/internal/authz/keys`, `/admin/setups/{name}/force-clean`.
- **[04-lifecycle-engine.md](04-lifecycle-engine.md):** `tearing_down` becomes `cleaning`
  (teardown + verify + reconcile), and the `quarantined` state is added. Procedures run as job
  rows.
- **[05-provisioning.md](05-provisioning.md):** the four playbooks become roles under a single
  `deploy.yml` plus `cleanup.yml`. VM IPs are leased and set statically through cloud-init
  instead of being discovered through guest tools. The inventory is the lab's two XCP-ng hosts
  (`tg-01-xcp` 10.68.0.52, `dpu-01-xcp` 10.68.0.53) plus the DPU, and the VMs are made through
  Xen Orchestra's REST API (B-92, B-93).
- **Tech stack ([README.md](README.md)):** adds OpenTelemetry (SDK, Collector, Ansible
  callback), with Prometheus and Jaeger as optional dev-time containers. This is the only new
  technology. There is still no message queue: jobs are DB rows.
