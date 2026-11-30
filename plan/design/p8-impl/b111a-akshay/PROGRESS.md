# B-111a progress
- Stage 0: FINDINGS.md written; stopped for review.
- Akshay accepted the defaults for Q1-Q9 (incl. the `replay_roles` inventory key) and said to continue to the end.
- Baseline (BASE, .venv, /tmp worktree): 2532 passed, 4 skipped in 27:33 (logs/01). Worktree removed.
- Red (new files only, .venv): 121 failed, 1 passed (logs/02). All failures: the script, the two playbook files or the inventory names are missing. The pass is the 'nothing turns the flag on' guard, true at BASE.
- Implementation added. Script review found a wrong error code (unreadable /proc reported as a write failure): red first (logs/03: 1 failed, 2 passed), then fixed.
- Green (new files, .venv): 124 passed (logs/04). No existing test file was changed.
- During the baseline the log looked stalled once; checked (it had been written 3 seconds earlier), so nothing was stopped.
- The seven files were staged by name before the final run, so the runs cover the handed-over tree (d406470e24331c064ccc3955ff3e1efe098ff9e5).
- Final A (.venv, full suite): 2656 passed, 4 skipped (logs/05) = baseline 2532 + 124 new; the same 4 skips as the baseline.
- Final B (.venv-220, ansible files + both new files): 1637 passed, 1 skipped (logs/06). The background task that started it was
  reported with exit code -1, but the log has pytest's full summary and the runner's own "exit: 0". Not re-run. The cause of the -1 is unknown.
- Final C (Python 3.10, tests/dpu): 451 passed (logs/07).
- Patch applied to a fresh worktree at BASE: TREE MATCH; diff --check clean (logs/08). Both /tmp worktrees removed.
- Final A's background task was later also reported with exit code -1. Its log, like B's, has pytest's full summary and "exit: 0". Not re-run; cause unknown.
- COMMIT_MSG.txt corrected before SHA256SUMS: the evidence path (b111a-akshay) and the -1 note (A and B, not only B). No log, patch or FINDINGS.md was edited after Stage 0.
- FINDINGS.md was corrected once during Stage 0, before the review (24 CPT VFs, not 23; the DIY row).
- Left for Akshay: commit, push, PR.
