# X-WIRE-1 Stage 0: findings (read-only, at BASE)

BASE = `999bf965f3a07c93eb66ce2bb4cc1df73c68780b` (the merge of PR #30). All file:line below are at BASE.

## 1. The tick order (service/engine.py, `tick`, 1171-1191)

| # | Step | Line |
|---|---|---|
| 1 | `_recover_stale_jobs` (B-26) | 1181 |
| 2 | `_fail_stale_captures` (B-109c); catches its own failure, logs the class only (663-668) | 1182 |
| 3 | `_promote_ready_to_active` | 1183 |
| 4 | `_expire_active` | 1184 |
| 5 | `_start_due` | 1185 |
| 6 | `_run_pending` | 1186 |
| 7 | `_sweep_orphans` | 1187 |
| 8 | `_evaluate_health` (only with a query) | 1188-1190 |

B-112b-2's approval execution is NOT a tick step. `_tripwire_approvals` (505) and
`_tripwire_execute` (483) run in the tripwire check after verify_clean, in a cleanup or
reconcile job, so inside step 6. "After B-112b-2's approval execution" therefore means after line 1186.

## 2. The functions to wire

- `keys.execute_due_resets(conn, now: str, delete_snapshot) -> int` (keys.py:123). `now` is a STRING,
  compared with `execute_after` in SQL and stored as `executed_at` / `updated_at`. The DDL needs
  `YYYY-MM-DDTHH:MM:SSZ`, so the engine passes `_ts(now)`.
  - Transaction: its own `BEGIN IMMEDIATE` (125, outside the try), ONE for all due approvals; COMMIT
    at 161; any exception rolls everything back and is raised again (162-164). It cannot be called
    inside another transaction. No transaction is open between tick steps.
  - The callback gets 2 args, `(conn, row)`, inside that transaction (156).
  - It returns the number of approvals used up, including the no-op ones (140). It logs nothing.
- `snapshots.delete_snapshot(conn, snap_row, root)` (snapshots.py:408): the three files, then the row,
  then the audit row, in the caller's transaction. `_snapshot_prune` binds root the same way
  (engine.py:654-657), with `_snapshot_root()` (623).
- `tickets.sweep(now: datetime, mountinfo=DEFAULT_MOUNTINFO) -> int` (tickets.py:192).
  - It removes every entry that is not a regular file, or whose age is over 300 s or under -5 s
    (208-213).
  - It raises TicketError (fixed text) if the directory fails `_check_dir`. No directory: 0.
  - It already logs "ticket sweep: removed N" (count only) on every call (198, 216).
- `hostcheck.snapshots_in_use(conn)` (55); `require_safe_swap()` (49) raises HostCheckError with the
  fixed text `UNSAFE` (7). The API does the same check at startup (api.py:103-104).
- `main()` (1219): schema version 1228-1232, reverted schema 1233-1237, then the job timeout and
  `get_runner`. The swap check goes right after line 1237, before the runner is built.

## 3. Plan

1. `_sweep_tickets()` and `_execute_due_resets(db, now)`, in that order, between `_run_pending` (1186)
   and `_sweep_orphans` (1187). Each catches `Exception` and logs a fixed message plus the exception
   class, as `_fail_stale_captures` does. The exception text is never logged.
2. `main()`: `if hostcheck.snapshots_in_use(db)`: `require_safe_swap()`. On HostCheckError it prints
   `error: <fixed message>` to stderr and returns 1.
3. `tests/test_engine_wiring.py` (new), red first.

## 4. Questions, each with the default taken

- **Q-1. Which clock does the sweep use? DEFAULT: the engine's `_clock()` at the moment of the sweep,
  not the tick's `now`.** The task says `sweep(now)`, but the tick's `now` is set when the tick
  starts and the jobs run before this step.
  - A ticket the API writes during a long deploy has an mtime later than the tick's `now`. Over 5 s
    later, the sweep treats it as a future file and deletes a valid ticket.
  - B-110's DECISION 1 (the `_clock` docstring, 744) already uses this clock for `take`, for the
    same reason: a ticket's age comes from its mtime, which is wall-clock time.
  - Existing tests need this too. test_engine_restore.py ticks at a frozen NOW, months before the
    ticket's mtime, and expects untaken tickets to stay. `sweep(NOW)` would delete them.
  - The tests freeze `_clock` with monkeypatch.
- **Q-2. Where do the steps go? DEFAULT: after `_run_pending`, as the task's order says (section 1).**
  A sweep before the jobs would also delete an expired ticket before `take` sees it. The job's error
  would change from `ticket:invalid` to `ticket:missing`, which
  `test_an_expired_ticket_fails_with_ticket_invalid_and_is_removed` forbids.
- **Q-3. Which mountinfo? DEFAULT: `TICKET_MOUNTINFO` (734), as `take` uses (911).** In production it
  is `/proc/self/mountinfo`, the same as sweep's own default.
- **Q-4. Who logs the sweep's count? DEFAULT: `tickets.sweep` itself.** It already logs it on every
  call; a second engine line would repeat it. The engine logs the reset count, only when it is not 0,
  because `execute_due_resets` logs nothing.
- **Q-5. Which clock do resets use? DEFAULT: the tick's `now`, as `_ts(now)`.** It can only be late,
  never early, so a reset never runs before its hold ends.
- **Q-6. Change TickResult? DEFAULT: no.** A new field would change the printed "tick done" line.

None of these needs a stop. Q-1 is the one that departs from the task's literal wording; it must be
named in the commit message and the final report.

## 5. Risks and things to report

- **R-1 (tests on a live controller).** tests/conftest.py does not isolate `ticket_dir`, so tests
  that tick with the default setting now look at `/run/daolab/tickets`. Checked on this laptop in
  Stage 0: `/run/daolab` does not exist, so the sweep returns 0 and changes nothing. On a
  host where that directory exists, is owned by the test user and passes `_check_dir`, the tests
  could remove expired tickets (by the real clock, so not fresh ones). conftest.py is not in FILES:
  follow-up. The new test file sets its own ticket_dir under tmp_path.
- **R-2 (keys.py, Rama's).** All due resets share one transaction. If deleting one snapshot always
  fails, no other due reset is executed either. The tick and the other steps carry on, and it is
  retried every tick. Files already deleted stay deleted after the rollback; the retry accepts
  missing files. Fixing this needs one transaction per approval in keys.py: follow-up.
- **R-3.** The existing steps before ours do not all catch their own failures. If one raises, that
  tick ends before the new steps, and the next tick tries them again. Existing behaviour, unchanged.
- **R-4.** The sweep runs once per tick, after the jobs. During a long tick an expired ticket can
  stay on tmpfs past its 5 minutes. `take` still refuses it. Any once-per-tick placement has this.
- **R-5.** Swap is checked only when the engine starts. If snapshots are enabled while it runs, the
  startup check happens at its next start. The save, the ticket write and the restore each check
  swap themselves (snapshots.py:168, tickets.py:129, engine.py:907).
- **R-6 (docs).** p8-task-breakdown.md X-WIRE passes `snapshot_holds.delete_snapshot` and says
  "STOP after FINDINGS.md". This task's text replaces both (the B-109c callback for now; continue).
  snapshot-design.md:21 has one X-WIRE row that depends on B-108a; part 1 does not need B-108a.
  Not changed here.

## 6. Parity

With no due approval and no ticket directory, the new steps change nothing: the reset step opens and
commits an empty transaction, and the sweep returns 0. The one visible difference is the sweep's own
INFO line on each tick, which the task asks for. With no setup at `snapshot_enabled = 1`, the startup
swap check never runs. Evidence: the full suite plus a targeted flag-off test.
