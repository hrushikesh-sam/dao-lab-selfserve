# X-WIRE-1 progress

Log headers record UTC. BASE = 999bf965f3a07c93eb66ce2bb4cc1df73c68780b.

1. Stage 0: FINDINGS.md written before any code or test. Every question had a safe default, so the
   work continued, as the task allows. Q-1 departs from the task's literal wording: the sweep gets
   the engine's `_clock()` at that moment, not the tick's `now`.
2. Baseline: full suite in /tmp/xwire1-base (detached worktree at BASE), log 01. Started before the
   tests were written. The red and green runs below ran while it was still running, in the task
   worktree.
3. Red, first run (log 02, kept unchanged): 14 failed, 4 passed. 7 of the failures were for the
   WRONG reason: an IntegrityError in the test's own setup. `models.insert` set today's
   `created_at`, which is after the frozen `execute_after`. Only the test setup was changed: the
   approval is now inserted with its own timestamps. The engine was still unchanged.
4. Red, second run (log 03): 13 failed, 5 passed. All 13 fail because the steps or the startup check
   are missing (tickets not removed, key still active, steps not in the order, no failure message
   logged, engine started on unsafe swap, 0 swap checks). The 5 passes are guards that already hold
   at BASE: the pending/cancelled reset, the two flag-off tests, no swap check without a
   snapshot-enabled setup, and the schema checks before the swap check.
5. Code: service/engine.py only. Green (log 04): 18 passed.
6. The hashes of both files before the final runs are in log 05.
7. Baseline result (log 01): 2884 passed, 4 skipped, 0 failed (the task said about 2888).
8. Final A and B ran in parallel. A (log 06): 2902 passed, 4 skipped, 0 failed. B (log 07): 34 files,
   1610 passed, 1 skipped, 0 failed. C was not needed. No run stalled or had to be repeated. After
   both runs, the two files still had the hashes in log 05.
9. Staged the two files by name. The patch applied to a fresh worktree at BASE and gave the same
   tree; `--check` was clean (log 08). Both worktrees this session created under /tmp were removed.
10. Wrote COMMIT_MSG.txt and README.md, then SHA256SUMS last. Nothing was committed or pushed.
