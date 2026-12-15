# End-to-end audit report

- Repository: `C:\Users\kalar\Downloads\self_serve_DAO\failed-row-cleanup`
- Branch / PR: `failed-row-cleanup`, PR #39
- Audited commit: `a336d11` (`fix: reject invalid snapshot hold state transitions`)
- Audit date: 2026-12-15
- Scope: all `service/*.py`, dashboard, CLI, tests, playbooks, schema/migrations, config, docs/plan, and PR #39 review feedback.
- Legend: `[ ]` open; `[x]` resolved, crossed off, or determined not to be a defect at this commit.
- No service code was changed by this audit pass. Only this report was added.
- This is a source-level audit plus targeted dynamic verification, not a formal proof that no unknown defect exists.

---

## Second-pass verification (2026-12-15T13:00:00Z, independent re-audit at `509d998`)

Every claim below was re-checked against the source at `509d998` (= `a336d11` + this report). Original
findings are kept and annotated: **CONFIRMED**, **FALSE POSITIVE**, **ALREADY HANDLED**,
**PRODUCT DECISION**, **DOCS/HARDENING ONLY**, or **MISSED** (new). Severities were re-rated under the
threat model in each row: *user* = an authenticated normal user, *admin* = an admin action,
*operator* = operator-controlled YAML/config, *local* = a privileged local process on the controller.

**Key correction to the first pass:** almost every open item in the first report is **pre-existing**
(present on `rama` `9191fa7` before this PR) and is **not touched by PR #39**. A pre-existing defect is
a follow-up, not a reason to block this PR. Merge blockers are limited to defects that PR #39
introduces or worsens.

### Final verdict

**PR #39 is safe to merge as-is.** No merge blocker was found.

- The failed-row rule now matches the agreed design: a `failed` snapshot row is deleted only when its
  reservation is gone (`reservation_id IS NULL` or no row) or `released` with no pending/running job,
  and kept while the reservation is `cleaning`/`quarantined`/`failed`/live, so the D-7-4 retry can
  reuse it (`service/snapshot_holds.py:48-60`). The engine's old skip of failed rows is removed
  (`service/engine.py:1215-1223`), so the rule now lives in `due_deletions` as agreed.
- A `failed` reservation always reaches `released` after a clean cleanup/reconcile
  (`service/models.py:815` allows only `failed -> released`; `service/engine.py:597,710`), so a failed
  row on such a reservation is not leaked forever.
- CRLF/BOM: every CR in the PR diff is on a removed line; all 11 changed files are LF now, and the BOM
  in `service/snapshot_holds.py` / `tests/test_snapshot_holds.py` is gone.
- The duplicated test from the first review is gone (`tests/test_snapshot_holds.py:77` is the only
  definition).
- One test was weakened by this PR (M-1 below). It hides no current bug; restoring it is recommended in
  this PR because it is five lines, but it is not a blocker.

### Merge blockers

None.

**Recommended before merge (cheap, not blocking):** M-1 (restore the failed-row coverage in the
lost-key reset test).

### Final CI / test status

- PR #39 head `509d998`: `OPEN`, `mergeable: true`, `mergeable_state: clean`.
- GitHub CI on `509d998`: all six checks `success`: `test (3.12)` ×2, `test (3.13)` ×2, `dpu-scripts` ×2
  (push and pull_request runs).
- Independent targeted run (fresh venv, `pip install -e ".[ansible]"`, real `age` v1.1.1):
  `tests/test_snapshot_holds.py tests/test_api_snapshots.py tests/test_engine_wiring.py
  tests/test_engine_wiring2.py tests/test_cli_rotation.py tests/test_rotation.py` → `93 passed, 1 warning`.
- **Local full-suite failure (first pass, WSL): a local harness issue, not a repo issue.**
  `tests/test_age_install.py:290` runs the nested pytest with `sys.executable`, in an environment with
  `HOME=<tmp_path>` (`:288`). If pytest was installed with `pip install --user`, the clean `HOME`
  hides the user site, so `python3 -m pytest` cannot import pytest. The `git check-ignore` failure
  (`:401`) depends on the checkout (a Windows path under WSL / a worktree `.git` file). CI is green.
  Fix locally: run the suite from a venv (`python3.12 -m venv .venv && .venv/bin/pip install -e ".[ansible]"`).
  Also: `AGENTS.md` asks for `make test`; note the Makefile loads `.env`.

### Missed issues found in second pass

- [ ] **M-1 (PR #39, Medium, confidence High): the lost-key reset test lost its failed-row case.**
  Evidence: `tests/test_engine_wiring.py:82` changed `saved_row(..., state="failed")` to a plain saved
  row (diff `9191fa7..509d998`). Before, the `Reset` fixture proved that an executed reset deletes a
  `failed` row of the key too (`service/keys.py:219-222` deletes every snapshot with the key's
  `key_id`). The fixture's failed row had `reservation_id` NULL, so the new rule deleted it on the
  first tick and the test was changed instead of the fixture. Impact: coverage only; the code still
  deletes failed rows on reset. Trigger: none at runtime. Necessary before merge: no (recommended).
  Better fix: keep `state="failed"`, and attach that row to a second reservation in state `cleaning`
  with no jobs, so `due_deletions` keeps it until the reset runs. Test: the existing reset tests, with
  `untouched()` still counting 4 rows. Restricted files: `tests/test_engine_wiring.py` only. Task:
  AUD-01 (Rama, in this PR or right after).
- [ ] **M-2 (PR #39, Low, confidence High): an admin's own hold is labelled "admin".**
  Evidence: `service/api.py:1408-1412` sets `held_by = "admin"` when the requester's *role* is admin.
  When the snapshot owner is an admin and places an own hold through `POST /snapshots/{id}/delete`,
  the dashboard shows "by admin / admin hold (owner may cancel)" for their own hold. Impact: a
  cosmetic label. Better fix: `held_by = "own" if row["delete_requested_by"] == row["user_id"] else
  "admin"`. Test: `test_own_hold_by_an_admin_owner_is_labelled_own` in `tests/test_api_snapshots.py`
  (fails now, passes after). Task: AUD-02 (Rama).
- [ ] **M-3 (pre-existing, Low): an orphan restore ticket holds S, not "no key".** The first pass is
  right that the ticket file holds the per-snapshot key S (`service/tickets.py:128-154`). An earlier
  review note ("it holds no key") was wrong. Exposure: tmpfs, 0600, owned by the service user, at most
  5 min (`service/tickets.py:15`). See H-5.
- [ ] **M-4 (process, no code impact): PR #39 edits `service/engine.py`**, which `AGENTS.md` reserves
  for Akshay "unless the task row says so". The change (`service/engine.py:1215-1223`, removing the
  engine's failed-row skip) is the one Akshay asked for on PR #35, so it is approved in substance.
  Record it on the PR so the rule isn't read as broken.

### Re-verification of the first-pass findings

#### Resolved / crossed off (first pass): all re-verified

- [x] ~~Admin-placed snapshot holds were displayed as user holds.~~ Fixed in `9ba71a7`. Re-verified; see M-2 for a label edge case.
- [x] ~~`key rotate --complete` could collide on an existing `.retired` name.~~ Fixed in `bdd1143` (`service/cli.py:374-378`), covered by `e11e823` (`tests/test_cli_rotation.py:285`).
- [x] ~~Orphan failed snapshot rows were never deleted.~~ Fixed in `efe21db`.
- [x] ~~Failed snapshot rows were deleted while their reservation still had pending/running retry work.~~ Fixed in `e0ef090` (`service/snapshot_holds.py:48-60`). Tests: `tests/test_engine_wiring.py:277`, `tests/test_engine_wiring2.py:141`, `tests/test_snapshot_holds.py:77`.
- [x] ~~Snapshot hold files had BOM/CRLF inconsistencies.~~ Normalized in `a135b03`; 0 CR in all changed files at `509d998`.
- [x] ~~Invalid snapshot hold/cancel/admin-delete targets could produce silent no-ops or 500s.~~ Fixed in `a336d11`. Re-verified: on `SnapshotHoldError` the API rolls back the whole transaction, including the challenge consumption, so a refused action does not burn the challenge (consistent with "single-use CAS in the same transaction as the action").
- [x] ~~Reported "multi-engine double provisioning".~~ Re-verified FALSE POSITIVE: `service/engine.py:303-306` re-checks `held_by` and unfinished cleanup inside `BEGIN IMMEDIATE`. The narrower availability race is H-6.
- [x] ~~Reported "stale `schema.sql` is a runtime vulnerability".~~ Re-verified FALSE POSITIVE: `service/models.py:37-43` (`init_db`) always runs `schema.sql` and then `migrations.apply`.
- [x] ~~Reported "negative `DAOLAB_TOKEN_TTL_DAYS` creates an immediately expired token".~~ Re-verified FALSE POSITIVE: `service/cli.py:122-124` returns `None` (never expires) for `days <= 0`. Whether a *negative* value should be rejected is part of H-12.
- [x] ~~Reported "restore timeout is not validated".~~ Re-verified FALSE POSITIVE: `service/engine.py:829-831`.
- [x] ~~Reported "config default `DAOLAB_DEPLOY_VMS=false`".~~ Re-verified: `service/config.py:112` defaults to `true`; the drift is H-15.

#### Confirmed open problems (first pass): re-rated

Original text kept; the **second-pass** verdict follows each item.

- [ ] **H-1. Admin `force-clean --skip-verify` can release a reservation while mutating work is still active.** *(First pass: High.)*
  **Second pass: CONFIRMED, pre-existing, Medium (admin action), confidence High, not a merge blocker.**
  Corrected evidence: `service/api.py:651` reads `dirty` **before** `BEGIN IMMEDIATE` (`:671`), and the
  skip branch (`:675-678`) releases each reservation and clears IPAM with no check for a pending or
  running `reconcile`/`cleanup` job; a non-skip force-clean earlier may have queued exactly such a job
  (`:681-684`). Mitigations: skip is refused on snapshot-enabled setups (`:664-671`) and with
  `tripwire:` residue (`:653-662`); the engine re-checks the state when it claims a job
  (`service/engine.py:1034-1038`). So a *pending* job then fails harmlessly, but a job already
  *running* keeps acting on the board while its IPs are freed. Better fix: inside the transaction,
  re-read `dirty` and refuse skip with `409 invalid_state` (`reason: job_active`) while any dirty
  reservation has a pending/running `cleanup`/`reconcile` job; fail closed, don't cancel. Test:
  `test_skip_verify_refused_while_a_reconcile_is_running` (fails now with 200). Files:
  `service/api.py`, `tests/test_force_clean.py`. Task: AUD-03 (Rama).
- [ ] **H-2. Dashboard bearer tokens are stored in browser `localStorage`.** *(First pass: High.)*
  **Second pass: PRODUCT DECISION / HARDENING, Medium, not a merge blocker.** Confirmed at
  `dashboard/user.html:212,262,286,288` and `dashboard/admin.html:183,229,248,250`. This is the
  dashboard's existing token model (B-113a hardened the pages against XSS: escaped output, no inline
  handlers, lint and XSS tests), not a defect introduced here. The theft impact needs an injection
  first. Moving to HttpOnly cookies means adding CSRF protection and changing every API call. Decision
  needed: keep bearer tokens (document the threat model, optionally switch to `sessionStorage`), or
  cookie sessions. Task: AUD-10 (decision; Rama).
- [ ] **H-3. Redeploy endpoint has a validation-to-job-creation TOCTOU race.** *(First pass: Medium.)*
  **Second pass: CONFIRMED, pre-existing, Low, confidence High.** Evidence correct
  (`service/api.py:1121-1135`). Impact is smaller than stated: the engine re-checks the reservation
  state when it claims the job and fails a `deploy` job whose reservation is no longer
  `provisioning/ready/active` (`service/engine.py:189-195,1034-1038`). What remains is the slot window:
  a redeploy accepted just before `end_at` can run past it. Better fix: re-read the row and re-check
  state and slot inside the `BEGIN IMMEDIATE`. Test: `test_redeploy_rechecks_state_inside_the_transaction`.
  Task: AUD-08 (Rama).
- [x] ~~**H-4. Restore success is not recorded in the audit log.**~~ **Second pass: FALSE POSITIVE /
  PRODUCT DECISION already taken.** The engine audits every restore outcome as `snapshot_restore`
  (`service/engine.py:841-846`), including status, reason, files and replay, with no secret. Not
  auditing the API request itself was an explicit decision on PR #34 ("no extra API audit row:
  acceptable since the engine audits restore"). No action.
- [ ] **H-5. Restore can leave an orphan secret ticket when DB work fails after the file write.**
  **Second pass: CONFIRMED, pre-existing, Low (local), confidence High.** Evidence correct
  (`service/api.py:1758-1767`: `tickets.write` then `create_job` then `COMMIT`; rollback at `:1765-1766`).
  The ticket holds S (see M-3), on tmpfs, 0600, swept after 5 min. Better fix: remember the written
  path and unlink it in the rollback path; never log the path. Test:
  `test_restore_job_failure_leaves_no_ticket` (monkeypatch `models.create_job` to raise; assert the
  ticket dir is empty). Task: AUD-07 (Rama).
- [x] ~~**H-6a. Snapshot key rewrap can leave file/DB divergence on rollback.**~~ **Second pass:
  ALREADY HANDLED (by design, with recovery).** The PUT runs inside `BEGIN IMMEDIATE`, checks the
  header, writes temp + fsync + `os.replace`, then updates with a rowcount check
  (`service/api.py:1453-1514`). The one possible divergence (a new file with the row on the old key)
  is the documented crash window, and the CLI repairs it: when the old identity can't open a `key.age`,
  `--complete` tries the new identity and re-PUTs the same bytes (`service/cli.py:328-345`), covered by
  `tests/test_cli_rotation.py`. Only the directory-permission hardening remains (H-18).
- [ ] **H-6b. Key-reset execution deletes snapshot files inside a DB transaction before commit.**
  **Second pass: DOCS/HARDENING ONLY, Low; the proposed fix is rejected.** Evidence correct
  (`service/keys.py:188-231`). The order "files, then row" is deliberate (design: no orphan encrypted
  files). A failure rolls back the transaction, and the retry deletes the rest (missing files are
  tolerated); this is tested by `test_a_reset_that_cannot_delete_a_file_is_rolled_back_and_retried`
  (`tests/test_engine_wiring.py:294`). The proposed reverse order (commit rows, then delete files)
  would leave encrypted payloads on disk after a crash, which is worse for privacy. No code change;
  document the convergence in plan/09. Task: AUD-09 (docs).
- [ ] **H-6. Setup availability is not rechecked inside the provisioning transaction.**
  **Second pass: CONFIRMED, pre-existing, Low-Medium (admin), confidence High.** Evidence: candidates
  come from `scheduler.startable_queued` (`service/scheduler.py:364`), but inside the transaction only
  `held_by` and unfinished cleanup are re-checked (`service/engine.py:302-306`). An admin can set
  `maintenance` (or the API can quarantine) between the candidate read and the transaction. Better
  fix: `if not scheduler.setup_available(db, r["setup_id"]): raise _Skip` inside the `with _txn(db)`.
  Test: `test_start_due_rechecks_availability_under_the_lock`. Files: `service/engine.py`,
  `tests/test_engine*.py`. Task: AUD-04 (**Akshay**, per `AGENTS.md`).
- [ ] **H-7. An unexpected post-claim exception can leave a job wedged in `running`.**
  **Second pass: CONFIRMED, pre-existing, Medium, confidence High.** Corrected evidence: `_run_job`
  (`service/engine.py:1023-1066`) claims, then calls `_context()` (`:1044`), `otel.job_span`,
  `set_job_trace_id` and the `_run_*` functions outside a catch-all; `_run_pending` (`:1185-1187`) has
  no per-job guard. The job is requeued only after `DAOLAB_JOB_TIMEOUT_SEC` (1800 s,
  `service/engine.py:247-255`), and a deterministic error then repeats forever. Better fix: a
  catch-all per job in `_run_pending` that marks the job `failed` with a fixed code (`engine_error:
  <ExceptionType>`), never the message, and continues the tick; no infinite requeue. Test:
  `test_a_crash_after_claim_fails_the_job_and_the_tick_goes_on`. Task: AUD-05 (**Akshay**).
- [ ] **H-8. Live SSH password is passed through ansible-runner extravars.**
  **Second pass: CONFIRMED, pre-existing, Medium (local), confidence High.** Evidence:
  `service/runner.py:792` (`daolab_access_password`) goes into `extravars` (`:820-873`), which
  ansible-runner persists as `env/extravars` in the job's private data dir. F-5-1 already moved the
  internal secret to a 0600 file for exactly this reason (`service/runner.py:866-869`), but not the
  per-reservation password. The DB copy is wiped after the slot (`service/engine.py:1099`), the
  artifact copy is not. Better fix: the same secret-file mechanism (`_write_secret_file`, removed in
  `finally`), with the playbooks (`roles/dpu_access`, `roles/host_vm`) reading the file. Test:
  `test_access_password_is_not_in_extravars_or_artifacts` (canary password; grep the job dir).
  Task: AUD-06 (**Akshay**; touches `runner.py` and playbooks).
- [ ] **H-9. Usecase `app` is not allowlisted before being used as a playbook path.**
  **Second pass: CONFIRMED, pre-existing, Low (operator), confidence High.** Evidence correct
  (`service/catalog.py:303-305`, `service/runner.py:1081-1086`). Only an operator who already
  controls the repo's YAML and playbooks can set it. Hardening: `^[a-z0-9][a-z0-9_-]*$` plus a
  directory under `playbooks/apps/`, checked in catalog validation. Test:
  `test_catalog_rejects_app_names_outside_the_allowlist`. Task: AUD-11.
- [ ] **H-10. CLI snapshot download writes secret material with unsafe local permissions and unvalidated filename input.**
  **Second pass: CONFIRMED, pre-existing, Low; the severity is overstated.** Evidence correct
  (`service/cli.py:508-516`). The files are ciphertext (`.age`, `key.age` locked to the user's own
  key) plus `hdr.json`, which holds no user data, so "secret material" is too strong. The id comes from
  the user's own command line, and the API refuses a bad id. Hardening: validate
  `^[0-9a-f]{32}$`, directory 0700, files 0600 with `O_EXCL|O_NOFOLLOW`. Test:
  `test_snapshot_download_validates_id_and_writes_0600`. Task: AUD-12.
- [ ] **H-11. Dashboard CSP is report-only and incompatible with the actual pages.**
  **Second pass: PRODUCT DECISION / HARDENING, Low.** Report-only was the explicit B-113a scope (CSP
  Report-Only on the three pages). Enforcing needs the inline scripts and styles moved to static files
  first. Tracked with H-2 under AUD-10.
- [ ] **H-12. Config validation is largely absent for semantic invariants.**
  **Second pass: CONFIRMED, Low, hardening.** Evidence correct (`service/config.py:70-137`). A negative
  `DAOLAB_SNAPSHOT_QUOTA_PER_USER` refuses every snapshot-enabled booking (`service/api.py:1009`).
  Task: AUD-13.
- [ ] **H-13. Schema/documentation parity is untested.** **Second pass: DOCS/HARDENING ONLY, Low.** Task: AUD-14.
- [ ] **H-14. Plan docs still contain stale schema/state/job-kind descriptions.** **Second pass: DOCS ONLY, Low.** Task: AUD-14.
- [ ] **H-15. `DAOLAB_DEPLOY_VMS` default is inconsistent.** **Second pass: DOCS ONLY, Low.** Confirmed: `service/config.py:112` (`true`), `.env.example:26` and `scripts/run/showcase.sh:29` (`false`), `README.md:24,31`. Decision: which default is canonical. Task: AUD-15.

#### Low / hardening (first pass): re-verified, all DOCS/HARDENING ONLY, none blocking

- [ ] H-16. SSE holds one SQLite connection/worker for up to 15 min (`service/api.py:425-457`). Confirmed, Low. Task: AUD-16.
- [ ] H-17. `innerHTML` after `esc()` in the diagram fallback (`dashboard/user.html:304`, `dashboard/admin.html:264`). Confirmed, Low (escaped; the sink is unnecessary). Task: AUD-17.
- [ ] H-18. Rewrap may create the user directory with default permissions (`service/api.py:1487` uses `os.makedirs`, not `snapshots.ensure_dirs`). Confirmed, Low: the snapshot root is 0700, and capture normally created the directory already. Task: AUD-17.
- [ ] H-19. Missing defensive response headers. Confirmed, Low. Task: AUD-10.
- [ ] H-20. Future-dated Prometheus samples count as fresh (`service/health.py:123-131`). Confirmed, Low (clock skew). Task: AUD-18 (**Akshay**, `health.py`).
- [ ] H-21. XO path segments are not URL-encoded (`service/xo.py:82-91`). Confirmed, Low: the IDs come from XO responses or admin/CLI input. Task: AUD-18.
- [ ] H-22. No rate limiting. Confirmed, Low; better handled in the reverse proxy. Task: AUD-10.
- [ ] H-23. Ansible stdout/stderr can carry secrets into artifacts. Confirmed, Low; depends on `no_log` per task. Task: AUD-06 (canary test).
- [ ] H-24. README CLI surface is stale (`README.md:108` vs `service/cli.py:639-675`). Confirmed, docs. Task: AUD-14.
- [ ] H-25. Completion count is not machine-verifiable (`README.md:39`, `COMPLETION_LOG.md:10`: "71 of 72"). Confirmed, docs: the count predates Phase 8, which is tracked outside `plan/10`. Task: AUD-14.

### Product decisions / operator contracts (first pass: kept; one added)

- [ ] Admins may download snapshot payload/key files (`_snapshot_owner()` allows the owner or an admin). The files are ciphertext the admin cannot open. Decision: keep, or restrict to the owner.
- [ ] Booking limits: no explicit upper bound or far-future cap on hours.
- [ ] Setup availability blocks provisioning starts but not booking/placement (`service/scheduler.py:352-373`; `service/models.py:505-508` documents it as intended).
- [x] ~~Failed snapshots with no reservation/retry work are always due, even with a hold marker.~~ Confirmed as intended: holds and approvals only ever mark `saved` rows (`service/snapshot_holds.py:25`, `service/api.py:1586`).
- [ ] Byte-level snapshot quota: the quota counts rows (`service/api.py:1007-1011`); bytes need a size column (DDL sign-off).
- [ ] The single-engine-process assumption (job claiming is transactional; H-6 and H-7 matter more with several engines).
- [ ] At-most-once ticket consumption before execution (`service/engine.py:931-990`): fail-closed by design; the user requests a new restore.
- [ ] `DAOLAB_WEBHOOK_URL` is trusted operator configuration.
- [ ] A defensive assertion against overlapping live reservations in `/internal/authz/keys`.
- [ ] An IPAM quarantine correlation assertion.
- [ ] **Added:** an admin-placed delete hold can be cancelled by the owner (`clear_own_hold` clears any hold without an approval; the dashboard says "owner may cancel"). Confirm that is the intended policy; if not, an admin hold needs its own cancel rule.

### Better implementation plan (order for the coding agent)

1. **AUD-01** (tests only, Rama): restore the failed-row case in the reset fixture. Can ride in PR #39.
2. **AUD-03** (Rama): force-clean skip refuses while a cleanup/reconcile is pending/running; re-read
   `dirty` inside the transaction.
3. **AUD-05 + AUD-04** (Akshay, `engine.py`): a per-job catch-all after the claim; the availability
   recheck under the lock. Both are small and both fail closed.
4. **AUD-06** (Akshay, `runner.py` + playbooks): the access password through a 0600 secret file;
   a canary test for extravars and artifacts.
5. **AUD-07, AUD-08, AUD-02** (Rama, `api.py`): unlink the ticket on rollback; redeploy recheck inside
   the transaction; the hold label by requester identity.
6. Hardening and docs: AUD-09, AUD-11 … AUD-18.
7. Decisions: AUD-10 (token storage, CSP enforcement, headers, rate limits).

Rules for every row: one task ID at a time; the failing test first; only the files in the row; never
loosen or delete an existing test; secrets only via 0600 files, never in extravars, logs, audit
details or artifacts; diagnostics as fixed codes.

### Test / coverage gaps (re-verified)

- [ ] Reset deletes a key's `failed` rows (lost in PR #39; AUD-01).
- [ ] Force-clean skip while a reconcile/cleanup is running (AUD-03).
- [ ] Redeploy state/slot change between check and insert (AUD-08).
- [ ] No orphan ticket after a DB failure in restore (AUD-07).
- [x] ~~Restore audit output.~~ The engine's `snapshot_restore` audit already exists and is tested (H-4 is a false positive).
- [ ] Availability changing between candidate selection and the engine transaction (AUD-04).
- [ ] A non-`RunnerError` exception after the claim (AUD-05).
- [ ] The access password absent from extravars/artifacts (AUD-06).
- [ ] App-name allowlist (AUD-11); CLI download id and permissions (AUD-12); future-dated samples and XO encoding (AUD-18); config validation (AUD-13); schema/docs parity (AUD-14).
- [ ] The local harness: run from a venv, not `pip install --user` (see Final CI / test status).

---

## First-pass report (as written at `a336d11`, kept for history)

### Verification status

- PR #39 head `a336d11d92d0f4ceb7204f7125adbfab89854eac`; state `OPEN`, `MERGEABLE`.
- GitHub CI for `a336d11`: all six reported checks are `SUCCESS` (`test (3.12)`, `test (3.13)`, `dpu-scripts`; duplicate workflow runs).
- Targeted verification in WSL: `python3 -m pytest tests/test_api_snapshots.py tests/test_snapshot_holds.py tests/test_engine_wiring.py tests/test_engine_wiring2.py tests/test_cli_rotation.py tests/test_challenges.py tests/test_approvals.py tests/test_keys.py tests/test_snapshots.py tests/test_runner_secret.py tests/test_dashboard_xss.py tests/test_migrations.py tests/test_migration_14.py tests/test_migrations_guard.py tests/test_config.py -q` → `379 passed, 1 warning in 13.21s`.
- Full WSL run `python3 -m pytest tests/ -q` did not finish within 900 s. It reached about 62% and had 11 failures, all in `tests/test_age_install.py`, caused by the nested test invoking `/usr/bin/python3 -m pytest` where `pytest` is not installed, plus one `git check-ignore` failure for the worktree path. CI is green, so these are local-environment/harness failures, not confirmed product-code failures. *(Second pass: agreed; cause explained above.)*
- Earlier targeted run for PR #39 changes: `python3 -m pytest tests/test_api_snapshots.py tests/test_snapshot_holds.py tests/test_engine_wiring.py tests/test_engine_wiring2.py tests/test_cli_rotation.py -q` → `74 passed, 1 warning`.

### Remaining ToDo (first pass)

1. Decide fix order: recommend force-clean race, redeploy TOCTOU, restore audit/ticket cleanup, and engine availability/post-claim guards first. *(Second pass: superseded by "Better implementation plan"; the restore audit is dropped as a false positive, and the redeploy TOCTOU moves down to Low.)*
2. Before editing, respect `AGENTS.md`: work one task ID at a time, write the failing test first, only edit files allowed for that task, and ask before touching Akshay-owned `engine.py`, `runner.py`, `ipam.py`, `access.py`, or `health.py`.
3. Do not merge or pull. Commit fixes separately from this report. Push code only after explicit approval.
4. Mark resolved items `[x]` with strikethrough in this file as fixes land.
5. Re-run targeted tests, then full CI; re-audit this report for newly introduced regressions after each fix.
