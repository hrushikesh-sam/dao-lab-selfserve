# B-108b — restore endpoint and `daolab restore` — evidence

Base `9007aa9e552bf22823ed4d7696c496bce8026649` (origin/rama, merge of PR #33 = B-108a). Evidence is
published as named in the commit message: branch `akshay-p8-gate`, `plan/design/p8-impl/b108b-akshay/`.

| Stage | What | Result | Evidence |
|---|---|---|---|
| 0 | Read-only findings: B-108a endpoints and helpers, busy detection, aba.py contract | no mismatch with aba.py; 5 decisions with safe defaults | FINDINGS.md |
| 1 | Baseline, full suite at BASE, .venv (ansible-core 2.21.6) | 3054 passed, 5 skipped | logs/01-baseline-full-venv.txt |
| 2 | Red, the two new test files | 64 failed (no route / no command), 11 absence checks passed | logs/02-red-new-files-venv.txt |
| 3 | Green, new files + test_acceptance_tools.py | 209 passed | logs/03-green-new-files-venv.txt |
| 3b | Green after the cli.py line-ending fix (+ test_cli_keys.py) | 219 passed | logs/04-green-after-eol-fix-venv.txt |
| 4 | Final A and B, first try | interrupted by power loss (logs kept, do not count) | logs/05-…, logs/06-… |
| 5A | Final A, .venv full suite | 3129 passed, 5 skipped (baseline + 75 new) | logs/07-final-A-full-venv-rerun.txt |
| 5B | Final B, .venv-220 (2.20.11), 36 ansible files + 2 new | 1937 passed, 1 skipped | logs/08-final-B-ansible-files-venv220-rerun.txt |
| 5C | tests/dpu on Python 3.10 | not needed (no tests/dpu or DPU script change) | — |
| 6 | Patch, tree match on a fresh BASE worktree, `git diff --cached --check` | TREE MATCH `c0d705a638053125147f94ad1555cea09d452d09`, clean | logs/09-apply-check.txt, B108b-restore.patch |

Files: `service/api.py`, `service/cli.py`, `scripts/acceptance/mock_suite.sh`, `tests/test_api_restore.py` (new),
`tests/test_cli_restore.py` (new). Commit message: COMMIT_MSG.txt. Checksums: SHA256SUMS (written last).
