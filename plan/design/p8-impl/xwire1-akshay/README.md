# X-WIRE-1: wire the ticket sweep, key resets and swap check into the engine (evidence)

Base `999bf96` (the merge of PR #30). Branch `xwire1`. Nothing is committed or pushed. The two files
were staged by name by the Claude Code session; Akshay commits and pushes them. Evidence location
for the commit message: branch `akshay-p8-gate`, `plan/design/p8-impl/xwire1-akshay/`.

Log headers record UTC. The Stage 0 facts, questions and defaults are in FINDINGS.md. Q-1 (the
sweep's clock) departs from the task's literal wording. COMMIT_MSG.txt is the commit message.

## Stages

| # | Stage | Environment | Scope | Result | Log |
|---|---|---|---|---|---|
| 0 | Discovery (read-only) | none | reading at BASE | FINDINGS.md; no stop needed | FINDINGS.md |
| 1 | Baseline | fresh worktree at BASE, Python 3.12.13, ansible-core 2.21.6 | full suite | 2884 passed, 4 skipped | logs/01-baseline-full-venv.txt |
| 2a | Red, first run (7 of the failures are a test setup error) | engine unchanged, 3.12.13 / 2.21.6 | the new test file | 14 failed, 4 passed | logs/02-red-new-file-venv.txt |
| 2b | Red, test setup fixed | engine unchanged, 3.12.13 / 2.21.6 | the new test file | 13 failed, 5 passed | logs/03-red-new-file-venv-rerun.txt |
| 3 | Green | 3.12.13 / 2.21.6 | the new test file | 18 passed | logs/04-green-new-file-venv.txt |
| 4 | Hashes before the final runs | none | the two changed files | recorded; the same after A and B | logs/05-hashes-before-final.txt |
| 4A | Final, full suite | 3.12.13 / 2.21.6 | full suite | 2902 passed, 4 skipped, 0 failed | logs/06-final-A-full-venv.txt |
| 4B | Final, ansible floor | 3.12.13 / 2.20.11 | the 33 test files that mention ansible, and the new one | 1610 passed, 1 skipped, 0 failed | logs/07-final-B-ansible-files-venv220.txt |
| 4C | Final, DPU Python | none | not run: no DPU script or `tests/dpu` file changed | none | none |
| 5 | Patch and tree | the index; a fresh worktree at BASE | `git apply --index` | TREE MATCH; `--check` clean | logs/08-apply-check.txt |

2902 = 2884 + 18. The skips are the same as in the baseline: playwright, and sshd three times (once
in B). Nothing was run against a real board, controller database or ticket directory with files in it.

## The patch

| Item | Value |
|---|---|
| File | XWIRE1-engine-wiring.patch |
| sha256 | 5501aeeed4c38d61e074efa53801267de5a19bf7538e3c7d5bc189ff703d3be7 |
| Tree (`git write-tree`) | cc0162d70710599713704afd1d89f4fc295425ea (TREE.txt) |
| Files | 2 (450 insertions, 3 deletions); 1 new file, mode 100644 |

```
git add service/engine.py tests/test_engine_wiring.py
```
