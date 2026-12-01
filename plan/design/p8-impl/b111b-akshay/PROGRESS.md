# B-111b progress
- BASE = ad8ffa86d3dc43602691629ae65f003046d60db0 (`git log --oneline -3`: ad8ffa8, 50efa13, 5c0fb44).
- Stage 0: FINDINGS.md written (read-only). Stopped on §3: three existing assertions in two test files outside FILES.
- Akshay's answers (FINDINGS.md is not edited after Stage 0, so they are recorded here):
  - Q1: yes, the three edits, with one change. C2: keep the line and assert RESTORE_REPLAY_ENABLED is True.
    C1: exact audit with "replay": "none". C3: zero hits in inventory and playbooks, exactly one in service
    (service/runner.py), sent only for snapshot-enabled setups. Both files join FILES for these edits only.
    The commit message lists them under "Changed existing tests" (file:line, old and new assertion, why).
  - Q2: leave the shared extra vars alone and add no new place that sends the sign-off. Add one test: sign-off
    false -> profile_replay.yml refuses, nothing written, fixed reason. Narrowing goes under Follow-ups,
    not For Rama.
  - Continue to the end. Q3-Q8: the defaults in FINDINGS.md §6.
- Baseline started in /tmp/b111b-base (logs/01).
- Red (.venv): 108 failed, 103 passed in the new and touched test files, plus the one edited guard test in
  tests/test_playbooks_profile.py (logs/02). No implementation existed yet. The E-lines show the missing pieces.
  The 103 passes include the existing tests in the touched files.
- Before the red run, two fixes to the new tests: an assertion with an `or` was made exact, and the runner's
  per-run files now go under tmp_path (DAOLAB_RUNTIME_DIR).
- Implementation added: service/snapshots.py, service/runner.py, service/engine.py. No setting was needed, so
  service/config.py and the example settings file are unchanged.
- Green, first run (.venv): 239 passed, 1 failed (logs/03, kept). The failure was a wrong number in my new end-to-end
  test: I expected files = 2. By its contract, the restore script counts archive members, including directories
  (daolab-restore.py:18), so 5 is right. Only the new test changed. That file was run again alone: logs/04.
- Baseline (BASE, .venv, /tmp worktree): 2757 passed, 4 skipped, 1 warning, exit 0 (logs/01). The task expected about
  2758 passed. Nothing failed; the one-test difference was not investigated. It ran at the same time as the red
  and green runs, which were in ~/b111b. The baseline's /tmp worktree was removed.
- The end-to-end file run alone: 2 passed (logs/04).
- The eight files were staged by name before the final run; tree fe836251741bb3abdb73cabc18c83ec28e751015.
- Final A and B started in parallel (logs/05, logs/06). C was not run: no DPU script or tests/dpu file changed.
- Akshay asked to stop both final runs and run them again. Both were stopped before they finished: A (logs/05) after its 57%
  line and B (logs/06) after its 50% line. Neither log has a pytest summary or an exit line, so neither is a result.
  No failure shows in the partial output. Both logs are kept unchanged.
- Checked before the re-run: no leftover pytest or ansible process from ~/b111b, and the same staged tree
  (fe836251741bb3abdb73cabc18c83ec28e751015). Full re-runs started in parallel: A in logs/07, B in logs/08.
- Final B re-run (.venv-220, 33 files): 1582 passed, 1 skipped, exit 0 (logs/08).
- Final A re-run (.venv, full suite): 2873 passed, 4 skipped, exit 0 (logs/07) = the baseline 2757 + 116 new tests
  (72 + 2 + 42); the same 4 skips. The staged tree was still the same after both runs.
- Patch applied to a fresh /tmp worktree at BASE: TREE MATCH; diff --check clean (logs/09). Worktree removed.
- COMMIT_MSG.txt and README.md written, then SHA256SUMS last.
- Left for Akshay: commit, push, PR.

## Change after the first hand-over (Akshay, before any commit)
- Akshay: quarantine means the board may be in a bad state, and a replay that never ran touched nothing. The engine
  now decides two skips before it starts profile_replay.yml: another use case (usecase_differs), and sign-off off
  (replay_not_allowed). In both, the job succeeds and the reason is audited. A replay that ran is handled as before.
  This replaces the Q3 default in FINDINGS.md (not edited).
- SUPERSEDED: the final A and B in logs/07 and logs/08, the apply check in logs/09, B111b-profile-engine.patch and
  TREE.txt (tree fe836251741bb3abdb73cabc18c83ec28e751015). All are kept unchanged.
- Audit: a skipped replay has status restored, replay skipped and reason replay:<code>, the same format as failures.
- Red (.venv, the two touched test files): 11 failed, 73 passed against the unchanged engine (logs/10). The direct
  playbook test (sign-off off -> it refuses and writes nothing) was already green: the playbook is unchanged.
- Green (.venv, the same two files): 84 passed (logs/11). After it, only comments changed: one sentence of the engine
  docstring and one runner.py comment. The final A and B run on the result.
- The same eight files were re-staged by name; the new tree is in TREE-v2.txt. Final A (logs/12) and B (logs/13)
  started in parallel on it. C is still not needed.
- Final B (.venv-220, 33 files): 1592 passed, 1 skipped, exit 0 (logs/13). Final A (.venv, full suite): 2883 passed,
  4 skipped, exit 0 (logs/12) = the baseline 2757 + 126 new tests (81 + 3 + 42); the same 4 skips.
- B111b-profile-engine-v2.patch applied to a fresh /tmp worktree at BASE: TREE MATCH
  (acbf74dabde196cdef06d063f5f2df96c2526ba9); diff --check clean (logs/14). Worktree removed.
- COMMIT_MSG.txt and README.md updated, then SHA256SUMS rewritten last. Left for Akshay: commit, push, PR.
