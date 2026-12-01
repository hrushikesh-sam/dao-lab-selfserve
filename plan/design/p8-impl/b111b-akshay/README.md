# B-111b: the device profile in the save and restore flow (evidence)

Base `ad8ffa8` (the merge of PR #28). Branch `b111b`. Nothing is committed or pushed.
Evidence location: branch `akshay-p8-gate`, `plan/design/p8-impl/b111b-akshay/`.
Expected tree: `acbf74dabde196cdef06d063f5f2df96c2526ba9` (TREE-v2.txt). Log headers are in UTC.
Patch: `B111b-profile-engine-v2.patch`, sha256
`cd2e65e987eb29ad41fac1035744bf70cc5249dfe5e8f08cdfeb55eca9d1eb39`.

**SUPERSEDED, kept unchanged:** logs/07, 08 and 09, `B111b-profile-engine.patch` and `TREE.txt` (tree
`fe836251…`). They are from before the engine's two skips. FINDINGS.md's Q3 default (sign-off off
-> quarantine) is superseded too; see PROGRESS.md.

## In short
The save of a snapshot-enabled setup now puts the board's profile (or null) in hdr.json. After a
restore, the engine replays it before the job can succeed. If the use case differs or the sign-off
is off, the engine skips the replay without starting the playbook, and the job succeeds. A replay
that runs and goes wrong quarantines the setup; the home stays restored. Stage 0 stopped on three existing
assertions. Akshay's answers are in PROGRESS.md, because FINDINGS.md is not edited after Stage 0.
COMMIT_MSG.txt lists each edit.

## Stages
| # | Stage | Environment | Scope | Result | Log |
|---|---|---|---|---|---|
| 0 | Discovery (read-only) | - | reading at BASE | stopped with questions, then answered | FINDINGS.md, PROGRESS.md |
| 1 | Baseline | /tmp worktree at BASE, 3.12.13 / 2.21.6 | full suite | 2757 passed, 4 skipped | logs/01 |
| 2 | Red | no implementation, 3.12.13 / 2.21.6 | 4 new or touched test files + the edited guard test | 108 failed, 103 passed | logs/02 |
| 3 | Green, first run | 3.12.13 / 2.21.6 | 5 new or touched test files | 239 passed, 1 failed (wrong count in the new test) | logs/03 |
| 3b | Green, that file alone | 3.12.13 / 2.21.6 | tests/test_profile_e2e.py | 2 passed | logs/04 |
| - | First final A and B | staged tree | stopped at Akshay's request | no result | logs/05, logs/06 |
| - | SUPERSEDED: A re-run | tree fe836251 | full suite | 2873 passed, 4 skipped | logs/07 |
| - | SUPERSEDED: B re-run | tree fe836251, 2.20.11 | the same 33 files | 1582 passed, 1 skipped | logs/08 |
| - | SUPERSEDED: patch + tree | tree fe836251 | git apply --index | TREE MATCH (old tree) | logs/09 |
| 4 | Red, the two skips | unchanged engine, 3.12.13 / 2.21.6 | 2 touched test files | 11 failed, 73 passed | logs/10 |
| 5 | Green, the two skips | 3.12.13 / 2.21.6 | the same 2 files | 84 passed; then only two comments changed | logs/11 |
| 6A | **Final, full suite** | staged tree, 3.12.13 / 2.21.6 | full suite | 2883 passed, 4 skipped (same skips) | logs/12 |
| 6B | **Final, ansible floor** | staged tree, 3.12.13 / 2.20.11 | 33 files: those that mention ansible + the new ones | 1592 passed, 1 skipped | logs/13 |
| 6C | Python 3.10 | - | not needed: no DPU script or tests/dpu file changed | not run | - |
| 7 | **Patch + tree** | fresh /tmp worktree at BASE | git apply --index | TREE MATCH; --check clean | logs/14 |

2883 = 2757 + 126 new tests: 81 in test_engine_replay.py, 3 in test_profile_e2e.py and 42 in
test_snapshots.py. The task expected a baseline of about 2758; the difference was not investigated.

## Files
FINDINGS.md, PROGRESS.md, COMMIT_MSG.txt, TREE-v2.txt, B111b-profile-engine-v2.patch, the
superseded TREE.txt and B111b-profile-engine.patch, logs/01-14, SHA256SUMS (written last; check with `sha256sum -c SHA256SUMS`).
