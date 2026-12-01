# B-114-tools progress
- BASE = 999bf965f3a07c93eb66ce2bb4cc1df73c68780b (`git log --oneline -3`: 999bf96, 9a40bad, c577c91).
- Baseline (full suite, .venv) started in /tmp/b114t-base (logs/01). It ran while Stage 0 was reading.
- Baseline result (logs/01): 2884 passed, 4 skipped, 1 warning, exit 0. The task expected about 2888 passed;
  nothing failed, and the 4-test difference was not investigated.
- Red (.venv, the two new test files): 109 failed, 23 errors, 3 passed, 1 skipped (logs/02). Every E-line is a
  missing tool file. The 3 passes are capacity tests of existing service code; the skip is quotas (B-108a).
  It overlapped the baseline, which ran in /tmp/b114t-base.
- Written after red: aba.py, plant_matrix.py, mock_suite.sh (not run yet).
- DENIED COMMAND: one Bash heredoc was denied and not run. It would have edited three files in this worktree
  (plant_matrix.py, aba.py, tests/test_acceptance_tools.py), created two (readback.py, timing.py) and read the
  end of logs/01. No reason was given. The likely cause is that its Python text contained the characters that
  rule 4 bans from shell commands (in the name of Python's environment mapping). Work stopped there.
  Akshay then allowed the same changes with Write/Edit, because the command only touched this worktree and
  ~/notes/b114t. Checked first: none of its changes had been made.
- Found on review, before any run: plant_matrix.py could log a plant as removed while the plant could still
  arrive (its answer was lost, then the un-plant said "absent"). Fixed with two tests. plant_matrix.py is never
  run on the board until the fix and its tests pass.
- readback.py, timing.py, README.md and p9-signoff.md written. The baseline's /tmp worktree was removed.
- Green, first run (.venv, both new files): 127 passed, 10 failed, 1 skipped (logs/03, kept). All 10 were the
  readback tests: my fake profile had a VF count for a role it did not record, which profile_ok refuses.
  Only that fixture changed.
- Also found when rereading: `hold` needs tripwire:ok, but the README said to run it in a live slot, where a
  deployed use case is usually a difference. Now: hold on the idle board, then book a slot and end it. Text only.
  FINDINGS.md section 6 has the older order and is not edited.
- Green, the tools file alone: 134 passed (logs/04).
- Probe (logs/05): the lost-answer fix was written before its two tests, so they had no red run. With the old rule
  put back in memory only, the late-arrival test FAILS as it should. The other test guards the opposite case and
  passes either way. This log is expected to show 1 failed.
- The board-side code on Python 3.10.12, fake roots only (logs/06): mock matrix 11/11 classes, the home script,
  readback collect, timing capture and finish; exit 0. C (tests/dpu on 3.10) was not needed: no tests/dpu file or
  existing DPU script changed.
- The nine files were staged by name; tree ee2b368e3612a332dd803c12f56b586495a8be8c. Final A and B ran in
  parallel on it. The index tree was the same after both.
- Final B (.venv-220, 35 files): 1729 passed, 2 skipped, exit 0 (logs/08). Final A (.venv, full suite): 3021 passed,
  5 skipped, exit 0 (logs/07) = the baseline 2884 + 137 new tests; the new skip is quotas (B-108a).
- mock_suite.sh for real, after A and B: all 8 groups ok on both venvs, 2102 passed and 1 skipped on each
  (logs/09). The index tree was still the same.
- The patch applied to a fresh /tmp worktree at BASE: TREE MATCH; diff --check clean (logs/10). Worktree removed.
  That ran during the mock_suite.sh run; it runs no tests.
- COMMIT_MSG.txt and README.md written, then SHA256SUMS last. Left for Akshay: commit, push, PR.
- Not in time order here: the Stage 0 line below came before the red run, and the baseline finished after the
  denied command. The rest is in time order.
- Stage 0: FINDINGS.md written. No question without a safe default, so the work continued as the task says.

## After the merge of rama (X-WIRE-1)
- Akshay committed B-114-tools (800bd8e) and merged origin/rama (a9026b4) into b114t. HEAD is the merge,
  b9b1315540220408149bfddf9d8b2b3eb94f9c7f; the worktree was clean.
- Red (.venv, tests/test_acceptance_tools.py): 2 failed, 132 passed (logs/11). Both failures are because of
  tests/test_engine_wiring.py, which was in no group: the coverage test, and the test that expects an exact list.
- One line added to scripts/acceptance/mock_suite.sh: tests/test_engine_wiring.py, in lifecycle. Nothing else changed.
- Green, the same file: 134 passed (logs/12).
- The lifecycle group's 9 files, taken from `mock_suite.sh --list`: 206 passed, 1 skipped (quotas) on .venv
  (logs/13) and on .venv-220 (logs/14), one after the other. They were run with pytest directly and ansible pinned,
  because the script has no option for one group. The full suite and the other groups were not re-run.
- Only scripts/acceptance/mock_suite.sh is staged (mode 100755). Tree: 5518edf940b16c21c4345b03b624fb4818e47276.
- README.md, TREE.txt, B114-tools.patch and COMMIT_MSG.txt describe the first commit and were not changed.
- COMMIT_MSG2.txt written, then SHA256SUMS last. Left for Akshay: commit, push, PR.
