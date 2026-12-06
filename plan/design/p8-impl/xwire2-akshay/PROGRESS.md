# X-WIRE-2 — progress

BASE = 9007aa9e552bf22823ed4d7696c496bce8026649. Task worktree: xwire2. Notes: ~/notes/xwire2/.

1. Stage 0: FINDINGS.md (B-108a interfaces with file:line, the delete_snapshot comparison: same
   behaviour, so no STOP for item 2; home_discard approvals found by an engine-side query + CAS;
   item 5 is not possible in my files: Q1).
2. Baseline: full suite in /tmp/xwire2-base (detached worktree at BASE), .venv, log 01:
   3054 passed, 5 skipped, 0 failed. The /tmp worktree was removed afterwards.
3. Red (log 02, new file only, before any code): 25 failed, 6 passed. Failures: the steps don't
   exist (nothing deleted, no wipe, no `_due_home_discards`), the resets still call
   snapshots.delete_snapshot, conftest sets no ticket dir. The 6 passes are guards that already
   hold (four "setup busy" waits, a cleared hold is kept, parity).
4. Code: service/engine.py (switch the reset callback; `_delete_due_snapshots`; `_discard_homes`
   and helpers; tick order), tests/conftest.py (autouse ticket dir under tmp_path + env var),
   scripts/acceptance/mock_suite.sh (lifecycle group += test_engine_wiring2.py).
   service/runner.py: not changed (not needed).
5. Green (log 03: test_engine_wiring2.py, test_engine_wiring.py, test_acceptance_tools.py):
   180 passed, **3 failed, all in X-WIRE-1's tests/test_engine_wiring.py**:
   test_a_reset_that_is_not_due_does_nothing, test_a_pending_or_cancelled_reset_does_nothing,
   test_a_reset_that_cannot_delete_a_file_is_rolled_back_and_retried. All new tests pass.

## STOPPED — question for Akshay (Q6)

Cause (one, for all three): X-WIRE-1's `Reset` fixture gives alice's key a `failed` snapshot
(tests/test_engine_wiring.py:82), and `Reset.untouched()` requires all 4 rows to still be there
after a tick (tests/test_engine_wiring.py:107-109). The new step does what B-108a specifies:
snapshot_holds.due_deletions returns failed rows at once (snapshot_holds.py:43; breakdown
"failed rows immediately — hold 0, design:112"), so the tick now deletes that failed row. The
reset itself still does nothing in those tests; only the failed row goes.

The fix needs tests/test_engine_wiring.py, which is not in FILES, and the rules forbid changing an
existing test's expectation. Options:
 A (my recommendation): allow a test-only edit of tests/test_engine_wiring.py that keeps every
   expectation: in `Reset`, make the third snapshot `saved` instead of `failed` (line 82), or
   stub `snapshot_holds.due_deletions` to [] in those three tests so they test the reset alone.
 B: change the engine so failed rows are not deleted while their key has an open reset. Not in
   any plan doc; I don't recommend it.
Nothing else is blocked: the rest of the plan (final A/B, patch, evidence) continues after the
answer.

Answer (Akshay): option A, stub form; models.py added to FILES for `home_discard_execute`;
item 5 dropped (Follow-up); defaults accepted.

6. tests/test_engine_wiring.py: helper `reset_alone` (line 204) stubs engine._delete_due_snapshots
   in the 3 tests (lines 211, 221, 287); fixture and assertions unchanged. service/models.py:
   `home_discard_execute` added to AUDIT_ACTIONS. New test
   test_the_discard_audit_action_is_a_listed_audit_action. Order slip: the one-line models.py
   change was made BEFORE that test was written, so that test has no red run.
7. Green (log 04, same 3 files): 184 passed, 0 failed.
8. Hashes before the final runs: log 05. Final A (log 06, .venv full suite) and final B (log 07,
   .venv-220, 35 files) started in parallel.
9. Final B (log 07): 1606 passed, 1 skipped, **11 failed, all in tests/test_engine_snapshot.py**
   (B-109c). Final A (log 06, .venv full suite): 3075 passed, 5 skipped, 11 failed: the same 11
   tests in tests/test_engine_snapshot.py, nothing else. Both logs kept unchanged.

## STOPPED again — plan conflict (rule 14), Q7

Cause: B-109c keeps a `failed` row on purpose so a retry reuses it (D-7-4, DDL v4.1 §3.5;
snapshots.py:18, :325, :382; engine.py:90, :727): the reconcile or force-clean of the same
reservation runs the save again on the same row. B-108a's due_deletions returns failed rows at
once (snapshot_holds.py:43; breakdown "failed rows immediately — hold 0, design:112"). Wired
together, the tick deletes a failed row in the same tick the capture failed, so:
 - B-109c's tests that check the failed row after a tick find no row (10 tests), and
 - test_force_clean_retries_a_failed_capture_on_the_same_row fails: the retry can't reuse it.
The failed row's files are already gone at failure (delete_attempt_files), so the row holds
no data, only the D-7-4 identity.

The 3 X-WIRE-1 tests stubbed under Q6 had the same root cause; I should have seen the wider
conflict then.

Options:
 C (recommended until Rama decides): the engine step deletes only the rows whose own hold ended
   (`state != 'failed'` filter on due_deletions' result, or skip failed rows); failed rows are
   left as today. Restores B-109c parity; the Q6 stub can then be dropped or kept.
 A: delete a failed row only when no retry can reuse it (reservation released, no pending or
   running job, not dirty/quarantined). New rule; needs Rama's agreement.
 B: Rama changes due_deletions (her file) to the agreed rule; X-WIRE-2 then wires it unchanged.
Nothing staged, no patch made.

## After the power loss

Akshay's message: the laptop lost power; Option C; restore tests/test_engine_wiring.py to BASE;
continue to the end. (I had not seen an earlier message choosing Option C; this message is
taken as that decision.)

10. Disk check after the power loss: all six task files matched log 05's hashes; git status
    unchanged. Every log 01-07 ends with its `exit:` line, so **no test run was in progress at
    the power loss and none is interrupted**; logs 01-07 stand as written. The session
    scratchpad under /tmp (the run script and the final-B file list) was cleared by the reboot
    and re-created with the same content; the first attempt at the red run produced no log (the
    script was missing), so nothing was run then.
11. tests/test_engine_wiring.py restored to BASE by reversing the three edits with the Edit tool
    (rule 3: no checkout); `git diff --quiet BASE -- tests/test_engine_wiring.py` passes. The Q6
    stub is gone; the file is no longer part of the change.
12. Tests first (Option C: the engine skips failed rows): in test_engine_wiring2.py the
    deletion tests now expect the failed row kept; new test test_a_failed_row_is_kept_for_its_retry.
    Red (log 08, before the engine change; test_engine_wiring2.py, test_engine_wiring.py,
    test_engine_snapshot.py): 19 failed, 63 passed. All 19 for the one reason: the tick deletes
    the failed row (5 in the new file, the 3 X-WIRE-1 tests, B-109c's 11).
13. engine.py: `_delete_due_snapshots` skips `state == 'failed'` rows (comment + docstring).
    Green (log 09, + test_acceptance_tools.py): 215 passed, 1 failed: my new test ticked at
    +48 h, past the fixture's lost-key reset (due at +24 h), which rightly deletes every
    snapshot of the key. Test fixed to tick at 0, 1, 23 h. Re-run of that file (log 10): 33
    passed.
14. Hashes before the final runs: log 11. Final A (log 12) and final B (log 13, 35 files)
    started in parallel. Final C not needed (no tests/dpu, no DPU script touched).
15. Final A (log 12): 3087 passed, 5 skipped, 0 failed (= 3054 at BASE + 33 new; the same 5
    skips). Final B (log 13, ansible-core 2.20.11): 1618 passed, 1 skipped, 0 failed. After both,
    the files still had the hashes in log 11.
16. Staged by name: scripts/acceptance/mock_suite.sh, service/engine.py, service/models.py,
    tests/conftest.py, tests/test_engine_wiring2.py. `git diff --cached --check` clean.
    Patch XWIRE2-engine-wiring.patch (git diff --cached --binary BASE, written with --output).
    Tree 2fdcc5d961ec0a616d84114db043a6ea0cbd9a97. Fresh worktree at BASE: apply --check and
    apply --index ok, TREE MATCH, --check clean (log 14); that worktree was removed. No /tmp
    worktree of this session is left.
17. COMMIT_MSG.txt and README.md written; SHA256SUMS last.
