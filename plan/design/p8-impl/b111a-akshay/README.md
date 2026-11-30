# B-111a — device profile: capture and replay (evidence)

Base `0b4927f` (local origin/rama, the merge of PR #25). Branch `b111a`. Nothing is committed or pushed.
Evidence location: branch `akshay-p8-gate`, `plan/design/p8-impl/b111a-akshay/`.
Expected tree: `d406470e24331c064ccc3955ff3e1efe098ff9e5`. Log headers are in UTC.

## In short
Capture records which driver each safe, named device uses, plus the hugepage and VF counts. Replay
puts back only what this use case's cleanup can undo, reads it back and writes its marker last.
Unsafe devices are recognised from the live board. The flag is off by default, and nothing calls
the replay yet (B-111b). The decisions are the defaults of FINDINGS.md §6 (Q1-Q9), all accepted.
Tests use a fake sysfs and a fake kernel; nothing ran on the board.

## Stages
| # | Stage | Environment | Scope | Result | Log |
|---|---|---|---|---|---|
| 0 | Discovery (read-only) | - | reading at BASE | FINDINGS.md | FINDINGS.md |
| 1 | Baseline | /tmp worktree at BASE, 3.12.13 / 2.21.6 | full suite | 2532 passed, 4 skipped | logs/01 |
| 2 | Red | no implementation, 3.12.13 / 2.21.6 | 2 new test files | 121 failed, 1 passed (the "flag is off" guard) | logs/02 |
| 2b | Red, error codes | first version of the script, 3.12.13 / 2.21.6 | 3 selected tests | 1 failed, 2 passed | logs/03 |
| 3 | Green | 3.12.13 / 2.21.6 | 2 new test files | 124 passed | logs/04 |
| 4A | Final, full suite | staged tree, 3.12.13 / 2.21.6 | full suite | 2656 passed, 4 skipped (same skips) | logs/05 |
| 4B | Final, ansible floor | staged tree, 3.12.13 / 2.20.11 | 30 files that mention ansible + tests/dpu/test_profile.py | 1637 passed, 1 skipped | logs/06 |
| 4C | Final, DPU Python | staged tree, 3.10.12 | tests/dpu | 451 passed | logs/07 |
| 5 | Patch + tree | fresh /tmp worktree at BASE | git apply --index | TREE MATCH; --check clean | logs/08 |

Note on 4A and 4B: both logs end with pytest's summary and `exit: 0`, but the background tasks that
started them were reported as -1. Cause unknown; not re-run (PROGRESS.md).

## Files
FINDINGS.md, PROGRESS.md, COMMIT_MSG.txt, B111a-profile.patch, logs/01-08, SHA256SUMS (written last).
