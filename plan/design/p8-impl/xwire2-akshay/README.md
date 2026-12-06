# X-WIRE-2 evidence

Task X-WIRE-2: the engine tick runs B-108a's due snapshot deletions and the home_discard
approvals; the lost-key resets delete through snapshot_holds.delete_snapshot; every test gets a
ticket dir under its tmp_path.

- Base: 9007aa9e552bf22823ed4d7696c496bce8026649 (merge of PR #33, B-108a)
- Tree: 2fdcc5d961ec0a616d84114db043a6ea0cbd9a97
- Patch: XWIRE2-engine-wiring.patch,
  sha256 2a56ccc08e99110c64d6a910331642a438057f353cc21050a92339e7ed0cdaac
- Commit message: COMMIT_MSG.txt. Findings (Stage 0): FINDINGS.md. Steps and decisions:
  PROGRESS.md (Q6, Q7, the power-loss check).

| Stage | Log | Venv / ansible-core | Result |
|---|---|---|---|
| Baseline at BASE, full suite | logs/01-baseline-full-venv.txt | .venv / 2.21.6 | 3054 passed, 5 skipped |
| Red, new file, before code | logs/02-red-new-file-venv.txt | .venv | 25 failed, 6 passed (expected) |
| Green, first try (before Q6) | logs/03-green-new-and-touched-venv.txt | .venv | 180 passed, 3 failed (X-WIRE-1 tests; Q6) |
| Green after Q6 answer | logs/04-green-after-answer-venv.txt | .venv | 184 passed (superseded) |
| Hashes before final (first) | logs/05-hashes-before-final.txt | | |
| Final A (first) | logs/06-final-A-full-venv.txt | .venv | 3075 passed, 5 skipped, 11 failed (Q7; superseded) |
| Final B (first) | logs/07-final-B-ansible-files-venv220.txt | .venv-220 / 2.20.11 | 1606 passed, 1 skipped, 11 failed (Q7; superseded) |
| Red, option C, before the engine change | logs/08-red-option-c-venv.txt | .venv | 19 failed, 63 passed (expected) |
| Green, option C | logs/09-green-option-c-venv.txt | .venv | 215 passed, 1 failed (test error, fixed) |
| Green, new file re-run | logs/10-green-option-c-rerun-venv.txt | .venv | 33 passed |
| Hashes before final | logs/11-hashes-before-final-option-c.txt | | |
| **Final A**, full suite | logs/12-final-A-full-venv.txt | .venv / 2.21.6 | **3087 passed, 5 skipped, 0 failed** |
| **Final B**, 35 files | logs/13-final-B-ansible-files-venv220.txt | .venv-220 / 2.20.11 | **1618 passed, 1 skipped, 0 failed** |
| Final C | — | — | not needed (no tests/dpu, no DPU script) |
| Apply check in a fresh worktree at BASE | logs/14-apply-check.txt | | TREE MATCH, --check clean |

No log was interrupted by the power loss: every log ends with its `exit:` line (PROGRESS.md
step 10).

Files: service/engine.py, service/models.py, tests/conftest.py, tests/test_engine_wiring2.py
(new), scripts/acceptance/mock_suite.sh. tests/test_engine_wiring.py is identical to BASE;
service/runner.py is not changed.
