# X-SUDO progress
| Date (UTC) | Stage | Result |
|---|---|---|
| 2026-11-30 | 0 (read-only) | BASE 0b4927f. The named test passes with CAN_BECOME False. The `vm:`-only symptom is reproduced with become off by PATH shadowing (probe-2; the first probe was faulty and its log is kept). FINDINGS.md written. **STOPPED (rule 13), waiting for Q1** |

Not started: baseline, red, green, final runs, patch, COMMIT_MSG, README, SHA256SUMS.
| 2026-11-30 | Q1 | Option A. Task renamed X-PATH (worktree, branch and notes folder keep `xsudo`). The "Not started" line above is from Stage 0 |
| 2026-11-30 | red | logs/02-red-old-fixture-venv.txt: 2 failed, both `['vm:daolab-r12-sink']`, with CAN_BECOME False |
| 2026-11-30 | green | logs/03-green-new-touched-venv.txt: 21 passed |
| 2026-11-30 | baseline | logs/01-baseline-full-venv.txt: 2532 passed, 4 skipped, 0 failed (CAN_BECOME False); /tmp worktree removed |
| 2026-11-30 | final B | logs/05-final-B-ansible-files-venv220.txt: 1515 passed, 1 skipped, rc=0 in the log. The background wrapper reported exit code -1 after the log was complete (pytest's rc line and the end timestamp are both there); not re-run |
| 2026-11-30 | final A | logs/04-final-A-full-venv.txt: 2534 passed, 4 skipped, rc=0 in the log (2532 + 2 new). The wrapper reported -1 here too, after the log was complete; not re-run |
| 2026-11-30 | final C | not run: no DPU script or tests/dpu file changed |
| 2026-11-30 | patch | logs/06-apply-check.txt: diff --check clean, TREE MATCH d6b97dd6; both files staged by name |
| 2026-11-30 | end | COMMIT_MSG.txt, README.md and SHA256SUMS written. Nothing committed or pushed. Rama's check output still open |
