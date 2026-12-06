# B-108b — progress

BASE = `9007aa9e552bf22823ed4d7696c496bce8026649` (origin/rama, merge of PR #33 = B-108a). Worktree: b108b.

| # | Step | Result | Log |
|---|---|---|---|
| 0 | Stage 0 read-only, FINDINGS.md | done; no question without a safe default, so continued | FINDINGS.md |
| 1 | Baseline: full suite, .venv, /tmp worktree at BASE (worktree removed after) | **3054 passed, 5 skipped** (34 min; machine shared with another session) | logs/01-baseline-full-venv.txt |
| 2 | Red: the two new test files | 64 failed, 11 passed. Failures: API = FastAPI's own `404 {"detail":"Not Found"}` (no route yet); CLI = argparse exit 2 (no `restore` command). The 11 passing are absence checks (canary / argparse refusals) that hold before the code exists. | logs/02-red-new-files-venv.txt |
| 3 | Green: new files + tests/test_acceptance_tools.py (mock_suite.sh coverage, aba.py) | 209 passed | logs/03-green-new-files-venv.txt |
| 3b | cli.py line endings: see note 1; green re-run (+ tests/test_cli_keys.py) | 219 passed | logs/04-green-after-eol-fix-venv.txt |
| 4 | Final A: full suite, .venv | **interrupted by power loss** (cut off at 1902 passed, 4 skipped, 0 failed; KeyboardInterrupt, no exit line). Log kept unchanged; does not count. | logs/05-final-A-full-venv.txt |
| 4 | Final B: .venv-220, the 36 test files that mention ansible + the 2 new files | **interrupted by power loss** (cut off at 1017 passed, 0 failed; KeyboardInterrupt, no exit line). Log kept unchanged; does not count. | logs/06-final-B-ansible-files-venv220.txt |
| 5 | Final A re-run (full suite, .venv, ansible-core 2.21.6) | **3129 passed, 5 skipped** (= baseline 3054 + 75 new; same 5 skips), exit 0 | logs/07-final-A-full-venv-rerun.txt |
| 6 | Stage (explicit names), patch, fresh BASE worktree apply | TREE MATCH c0d705a638053125147f94ad1555cea09d452d09; `git diff --cached --check` clean; /tmp worktree removed | logs/09-apply-check.txt |
| 5 | Final B re-run (same files, .venv-220, ansible-core 2.20.11) | **1937 passed, 1 skipped** (sshd not installed), exit 0 | logs/08-final-B-ansible-files-venv220-rerun.txt |

## Notes
1. service/cli.py at BASE has mixed line endings (60 CRLF lines, B-108a's block). The Edit tool rewrote the whole file as LF, so `git diff` showed 62 unchanged B-108a lines as changed. Fixed with a script that copies every unchanged line's bytes from BASE (`git show BASE:service/cli.py`) and keeps only the new lines from the working copy; afterwards `git diff --stat` = 71 insertions, 1 deletion (the handler-dict line that gains `"restore": cmd_restore`). New and changed lines are LF (a CRLF on an added line would fail `git diff --check`). Log 03 was before this fix, log 04 after.
2. The power loss also cleared the session scratchpad, which held the small log runner (writes the header: date, workdir, HEAD, venv, python, ansible-core, command; then pytest's output and the exit code). It was recreated with the same content before the re-runs 07 and 08. The working tree was checked intact after the reboot (same diffstat).
