# B-114-tools: the Phase 9 acceptance tools (evidence)

Base `999bf96` (the merge of PR #30). Branch `b114t`. Nothing is committed or pushed.
Evidence location: branch `akshay-p8-gate`, `plan/design/p8-impl/B-114-tools-akshay/`.
Expected tree: `ee2b368e3612a332dd803c12f56b586495a8be8c` (TREE.txt). Log headers are in UTC.
Patch: `B114-tools.patch`, sha256 `23138861eb6a7d985d79e320bbf01e84f7a4ff5d299fcf54d59f7507a4d846b5`.

## In short
Nine new files: the Phase 9 tools, a blank sign-off page and two test files. No existing file changed.
**Nothing ran on the board or against a deployed API.** A full A->B->A run needs B-108a and B-108b. The real
mount and proc plants have never run: they need root on a board. Rama reviews the plant table before any
board run.

## Stages
| # | Stage | Environment | Scope | Result | Log |
|---|---|---|---|---|---|
| 0 | Discovery (read-only) | - | reading at BASE | continued; every question had a default | FINDINGS.md |
| 1 | Baseline | /tmp worktree at BASE, 3.12.13 / 2.21.6 | full suite | 2884 passed, 4 skipped | logs/01 |
| 2 | Red | no tools yet, 3.12.13 / 2.21.6 | the 2 new test files | 109 failed, 23 errors, 3 passed, 1 skipped | logs/02 |
| - | One command denied | - | - | not run; Akshay allowed Write/Edit instead | PROGRESS.md |
| 3 | Green, first run | 3.12.13 / 2.21.6 | the 2 new test files | 127 passed, 10 failed, 1 skipped (one invalid fixture) | logs/03 |
| 4 | Green, that file alone | 3.12.13 / 2.21.6 | test_acceptance_tools.py | 134 passed | logs/04 |
| 5 | Probe: the old un-plant rule, in memory only | 3.12.13 / 2.21.6 | the 2 lost-answer tests | **1 failed as intended**, 1 passed | logs/05 |
| 6 | Board-side code on the board's Python | 3.10.12, fake roots | mock matrix (11/11), home script, collect, timing | exit 0 | logs/06 |
| 7A | **Final, full suite** | staged tree, 3.12.13 / 2.21.6 | full suite | 3021 passed, 5 skipped | logs/07 |
| 7B | **Final, ansible floor** | staged tree, 3.12.13 / 2.20.11 | 35 files: those that mention ansible + the new ones | 1729 passed, 2 skipped | logs/08 |
| 7C | tests/dpu on Python 3.10 | - | not needed: no tests/dpu file or existing DPU script changed | not run | - |
| 8 | **mock_suite.sh, for real** | staged tree, both venvs | 8 groups on each | all ok; 2102 passed, 1 skipped on each | logs/09-mock-suite-table.txt, logs/09-mock-suite-groups/ |
| 9 | **Patch + tree** | fresh /tmp worktree at BASE | git apply --index | TREE MATCH; --check clean | logs/10 |

3021 = 2884 + 137 new tests: 134 in test_acceptance_tools.py and 3 in test_acceptance_capacity.py. The new skip
is the quota test (B-108a). The task expected a baseline of about 2888; the difference was not investigated.
The red run overlapped the baseline run, which was in its own /tmp worktree.

FINDINGS.md is not edited after Stage 0. Its section 6 describes `hold` in a live slot. That order was wrong:
PROGRESS.md and scripts/acceptance/README.md have the right one (idle board first, then book and end a slot).

## Files
FINDINGS.md, PROGRESS.md, COMMIT_MSG.txt, TREE.txt, B114-tools.patch, logs/, and SHA256SUMS (written last; check
with `sha256sum -c SHA256SUMS`).
