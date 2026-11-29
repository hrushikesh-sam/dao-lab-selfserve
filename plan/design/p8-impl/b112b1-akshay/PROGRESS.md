# B-112b-1: progress

- BASE: `fc8b5baf6066287a6ba4e23610bb4b61d3fb82fc` (`origin/rama`; one `git fetch origin`, 29 Nov).
- Worktree: `~/b112b1`, branch `b112b1`.
- Logs: `logs/`. Every log has a header: date, workdir, HEAD, venv, python, ansible-core, command.
- Ansible is pinned on every run: `<venv>/bin` first on PATH, and `DAOLAB_TEST_ANSIBLE_PLAYBOOK=<venv>/bin/ansible-playbook`.
- Tests are run as `python -m pytest ...`, never `make test`: the Makefile loads the secrets file.

## Stage 0 (read-only)
- `FINDINGS.md` written. Reviewed on 29 Nov: decisions Q1 (delete `otelcol.yaml`), Q7 (reconcile deletes it too) and Q9 (README in scope); FILES = 11.
- The Q1 condition was checked from the code (FINDINGS §5): nothing starts or enables otel between bookings.
- One of my commands was denied because its text named the secrets file. I stopped and reported, and re-ran it without that part once approved.

## Stage 1
1. **Baseline**, once: full suite, `.venv`, in a fresh `/tmp` worktree at BASE (`logs/01-baseline-full-venv.txt`).
   - Result: **2343 passed, 4 skipped, 0 failed** (20:06).
   - Before it ran, I checked that the worktree imports its own `service/` package.
2. **12th file approved:** `tests/test_playbooks.py`, `Lab.run` default extra vars only (`daolab_dpu_root`, `otel_agent_config` under the lab dir).
   - Reason: without these defaults, the new cleanup tasks would have acted on the laptop's real `/etc/daolab` and `/tmp` in existing tests that pass no overrides.
   - Condition check, with only that change: `test_playbooks.py`, `test_vm_names_review.py` and `test_cleanup_flow.py` (`logs/02-harness-only-3files-venv.txt`).
     - Result: 130 passed, 1 skipped, 0 failed.
     - BASE collects the same 131 tests (`--collect-only`, nothing executed).
     - The one skip is the static `skipif(SSHD is None)` marker at `test_playbooks.py:1155`, so it skips the same way in the baseline.
     - The baseline had 0 failures. No result changed.
3. **fakelab:** opt-in `FAKELAB_SYSTEMD_DIR` added, plus `reset-failed` as a no-op.
4. **Red** (`logs/03-red-new-file-venv.txt`): the new file before any playbook change gave **8 failed, 4 passed**.
   - The 8 failures are items left on the board, a planted link, or a dangling enable link.
   - The 4 passes are the "booking made nothing" cases for none, dao-vpp, nginx-tls and ml-tvm, where there was nothing to remove.
   - After the red run I changed the test's diagnostics only, so a failure prints item names and no bytes (rule 8). No expectation changed.
5. **Code:** the playbook changes and the README lines.
6. **Green** on the new and touched test files (`logs/04-green-new-and-touched-venv.txt`): 104 passed, 1 skipped, 5 failed.
   - All of `test_playbooks.py` passed. The 5 failures were all in the new file, each `daolab: 2`.
   - Cause: the fake board's `etc/daolab` was made with this laptop's umask (0002 → 0775), and deploy's otel role sets it to 0755 (`roles/otel_agent/tasks/main.yml:9-13`). On the board, bringup makes it as root, so it is 0755.
   - Fix: in the new test's seed only, the seeded directories get the board's modes (0755; `tmp` 1777). No expectation changed.
   - Re-run of that file alone (`logs/05-green-new-file-rerun-venv.txt`): **12 passed**.
   - The one-time mode change by deploy is noted in COMMIT_MSG "For Rama".
7. **Final verification**, A and B in parallel:
   - A, `.venv` full suite (`logs/06-final-A-full-venv.txt`): **2355 passed, 4 skipped, 0 failed**. That is the baseline's 2343 + 12 new, with the same 4 skips.
   - B, `.venv-220` (ansible-core 2.20.11), the 26 test files that mention ansible, including the new one (`logs/07-final-B-ansible-files-venv220.txt`): **1384 passed, 1 skipped, 0 failed**.
   - No run stalled for 10 minutes.
8. **Package:**
   - Staged by explicit file names (12 files); `git diff --cached --check` clean.
   - Patch `B112B1-cleanup-residue.patch` (`git diff --cached --binary` BASE), sha256 `5861250d4115bd50b97ea65894ff16c74f2b3394469e472f34da98304ced7c20`.
   - Tree `6b5e22c6089f9410957403e4488dbc43f031cc78` (`TREE.txt`).
   - In a fresh `/tmp` worktree at BASE, `git apply --check` and `git apply --index` gave **TREE MATCH**.
   - **Deviation from rule 3:** that worktree was removed with `git worktree remove --force`. Git refuses without the flag because the patch was staged there. Only that throwaway worktree was affected.
   - The baseline worktree `/tmp/b112b1-base` was removed without force. `git worktree list` shows no `/tmp/b112b1*` left.
9. `COMMIT_MSG.txt` written. `SHA256SUMS` was written last.
