# X-WIRE-2 — Stage 0 findings (read-only)

BASE = 9007aa9e552bf22823ed4d7696c496bce8026649 (merge of PR #33, B-108a). All file:line at BASE.

## 1. B-108a interfaces as they really are

### service/snapshot_holds.py (57 lines)
- Line 1 starts with a UTF-8 BOM (`EF BB BF`). Python accepts it; harmless. Noted for Rama.
- `due_deletions(conn, now: str) -> list[Row]` (40-45): `SELECT * ... WHERE state = 'failed'
  OR (hold_approval_id IS NULL AND delete_after IS NOT NULL AND delete_after <= ?) ORDER BY id`.
  `now` is a string (compared as text; the engine passes `_ts(now)`). Failed rows come back
  whatever their hold. Approval-held rows (hold_approval_id set) never come back unless failed;
  B-105's hold effect only holds `saved` rows (approvals.py:52-56), so an approval-held failed
  row cannot arise from the code at BASE.
- `delete_snapshot(conn, snap_row) -> None` (48-57): 2 arguments. Root =
  `os.path.abspath(config.settings.snapshot_root)` read at call time (51). Files first via
  `snapshots.delete_snapshot_files` (52; missing = fine, snapshots.py:143-153), then
  `DELETE FROM snapshots WHERE id = ?` (53), then `models.audit(conn, "engine",
  "snapshot_delete", "snapshot", id, {snapshot_id, public_id, user_id, setup_id, state})`
  (54-57). **Opens no transaction** (runs in the caller's, or autocommits each statement).
- `place_own_hold` / `clear_own_hold` (19-37): not used by the engine.

### service/keys.py
- `execute_due_resets(conn, now: str, delete_snapshot) -> int` (123-165): opens its own
  `BEGIN IMMEDIATE` (125) and rolls back on any error (162-164). Calls `delete_snapshot(conn,
  snap)` (156) for every snapshot of the key, inside that transaction. Execution CAS inline
  (133-137).

### service/approvals.py
- `ACTIONS` includes `home_discard` (8); `HOLD_ACTIONS` = {lost_key_reset, home_discard} (9).
- `request` (68-116): home_discard needs `target_ref = setup:<name>` of a known setup (98-102).
- `decide` (119-161): on approve, `execute_after = now + 24 h` for HOLD_ACTIONS (42-45, 143).
  `EFFECTS` has only lost_key_reset (59): approving a home_discard changes nothing else.
- `cancel_by_owner` (164-193): CAS `state = 'approved' AND executed_at IS NULL` -> cancelled
  (177-182). Owner check via `challenges.approval_holds_user` (challenges.py:71-91).
- **No helper to list due home_discard approvals, and no execution function for them.**

### Playbook and runner
- playbooks/home_wipe.yml: gate `daolab_wipe_allowed is sameas true` twice (22-28, 44-52);
  reads only `setup` + the member facts (tasks/resolve.yml) and the login; does not use
  `reservation_id`. A setup with no DPU member: play 1 has no host, so the playbook "succeeds"
  without wiping (resolve.yml:63-68).
- runner `wipe(res, step, *, allowed)`: AnsibleRunner runner.py:927-930, MockRunner 598-607
  (records `res["id"]` in `wiped`). `verify_clean(res, step)`: AnsibleRunner 973-981 (home check
  only when the context has `snapshot_enabled`), MockRunner 679-694 (same rule).
- verify_clean.yml uses `reservation_id` only for the VM prefix `daolab-r<id>-` (41); its DPU
  checks (sessions, app units, processes, home) do not depend on the use case's roles.
- **No runner change is needed**: both methods take a context dict; the engine can pass a
  setup-only context.

### engine.py (X-WIRE-1)
- `_snapshot_root()` = `os.path.abspath(config.settings.snapshot_root)` (632-633).
- `_sweep_tickets` (1180-1185), `_execute_due_resets` (1188-1201: callback
  `lambda conn, row: snapshots.delete_snapshot(conn, row, root)`, 1194-1195), tick order
  (1214-1227): recover, stale captures, promote, expire, start, jobs, ticket sweep, resets,
  orphans, health.

## 2. delete_snapshot comparison (item 2)

| | snapshot_holds.delete_snapshot (48) | snapshots.delete_snapshot (408) as bound by engine (1193-1195) |
|---|---|---|
| arguments | (conn, row) | (conn, row, root); engine binds root |
| root | abspath(config.settings.snapshot_root) at call | abspath(config.settings.snapshot_root) at tick (engine 632) |
| files | snapshots.delete_snapshot_files | same function |
| missing file | fine (`_unlink` -> False) | same |
| other unlink error | raises | same |
| row | DELETE by id | same SQL |
| audit | engine / snapshot_delete / snapshot / id / same 5 keys | identical |
| transaction | none (caller's) | none (caller's) |

**Same behaviour.** Only difference: root is read per call instead of once per tick (same
value within one tick). No STOP: switch the callback.

## 3. How home_discard approvals are found (item 3)

B-108a gives no function. The rows carry everything needed: `action = 'home_discard'`,
`state = 'approved'`, `executed_at IS NULL`, `execute_after <= now` (DDL §3.6; index
`idx_admin_approvals_due`). DDL §3.6 table: home_discard `executed_at` is "set after the engine
discards the home"; p8-task-breakdown X-WIRE item 4 puts "the execution CAS; audit" in the
engine; B-108a's block says "Execution (the wipe on the DPU) is engine work (X-WIRE)". So
**the engine owns the query and the CAS** (same shape as keys.py:133-137). I read this as "not
missing", so no STOP. If Rama wants a helper in approvals.py later, the engine can switch to it.

## 4. Item 5 (log the ticket sweep only when > 0) — cannot be done in my files

- The "ticket sweep: removed 0" line is logged by **service/tickets.py:198 and :216**, not by
  engine.py (engine.py:1180-1185 logs only a failure).
- tests/test_engine_wiring.py:129 **asserts** `"ticket sweep: removed 0" in caplog.text`.
- Doing item 5 needs tickets.py and a change to an existing test's expectation; both are
  outside FILES and against rule 6. **Default: not done**; engine.py unchanged there.
  Question Q1 below.

## 5. Item 4 (conftest ticket dir)

- config.py:122 default `/run/daolab/tickets`; Settings is frozen (config.py:10), so the
  fixture uses `dataclasses.replace` + monkeypatch (as the existing tests do).
- No test asserts the default ticket dir (tests/test_config.py, test_tickets.py checked).
- tests/test_dashboard_e2e.py:33-55 starts a real engine subprocess with `{**os.environ, ...}`;
  today it sweeps the real `/run/daolab/tickets`. Setting `DAOLAB_TICKET_DIR` via monkeypatch
  .setenv too covers it. `runner.ansible_env` builds a fresh env (runner.py:1101), so the extra
  var cannot reach a playbook.
- The fixture points at `tmp_path/"tickets-unused"` and does NOT create it (sweep of a missing
  dir = 0; test_engine_wiring.py:331 checks a missing dir is not created).

## 6. Plan for engine.py

1. `_delete_due_snapshots(db, now)`: one `BEGIN IMMEDIATE` (rows selected under the write lock,
   so an owner's cancel can't race the delete), `snapshot_holds.due_deletions`, and per row a
   SAVEPOINT around `snapshot_holds.delete_snapshot`; a failing row is rolled back to its
   savepoint, logged (`snapshot delete failed: <class>`), and the rest go on. Count logged only
   when > 0. A step failure is logged and never stops the tick.
2. `_execute_due_resets`: callback = `snapshot_holds.delete_snapshot`.
3. `_discard_homes(db, rn, now)`: for each due home_discard (query above), resolve
   `setup:<name>`; wait if busy; else build a setup-only context (`id = reservation_id = 0`, the
   form resolve.yml documents for manual runs; members from the DB; no VMs/leases/password;
   `snapshot_enabled: True` to force the home check); re-check the approval is still due; run
   `rn.wipe(ctx, sink, allowed=True)`, then `rn.verify_clean(ctx, sink)`; only if both ok: CAS
   (`executed_at = tick now`) + audit `home_discard_execute` in one transaction. Failures log a
   fixed code and leave the approval unexecuted. Step sink logs step name + state only.
4. Tick order: ticket sweep, resets, **due deletions**, **home discards**, orphans.

## 7. Risks

- R1 (cancel race): the owner can cancel during the minutes the wipe runs; the CAS then fails
  after the home is already wiped. I re-check just before the wipe (window = one wipe), audit
  `status: approval_changed` and log a warning. Closing it fully needs a claim column or a
  "claimed" state (DDL change) — for Rama.
- R2 (retry storm): a wipe/verify that keeps failing runs home_wipe.yml + verify_clean.yml
  every tick (as specified: "retried next tick"). Suggest a backoff later (follow-up).
- R3 (no DPU member): the playbooks would "succeed" doing nothing. Engine treats a setup without
  a DPU member as a failure (`no_dpu`), never executed.
- R4 the run's Ansible artifacts go to `<artifacts>/job-sweep/` (no job row), next to the
  orphan sweep's. No secrets are passed (no access password in the context).

## 8. Questions (each with the default I take)

- Q1 item 5: allow editing service/tickets.py:198/216 (log only when > 0) and the expectation at
  tests/test_engine_wiring.py:129? **Default: no; item 5 left for a follow-up.**
- Q2 audit action name `home_discard_execute` is not in models.AUDIT_ACTIONS (models.py:528;
  the tuple is documentation, nothing enforces it). **Default: use it; add it to the tuple in a
  follow-up (models.py is not in FILES).**
- Q3 "busy" is wider than the task's list: also wait while (a) a reservation is `quarantined`,
  (b) any reservation of the setup has a pending/running job, (c) the setup's availability is
  not `available` (quarantined/maintenance). All only delay an irreversible wipe.
  **Default: wait in all these cases.**
- Q4 `execute_after IS NULL` on a home_discard: keys.py treats NULL as due; decide always sets
  it for home_discard. **Default: NULL is not due** (destructive action).
- Q5 approvals.py has no due/execute helper for home_discard (§3). **Default: engine-side query +
  CAS, as the plan says.**
