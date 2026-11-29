# B-110 progress

| When (UTC) | Stage | What |
|---|---|---|
| 2026-11-30 | 0 | FINDINGS.md written (read-only discovery); one denied command, reported |
| 2026-11-30 | 0 | Review answers recorded in FINDINGS §9.1 |
| 2026-11-30 | 1 | Baseline started: full suite, .venv, /tmp/b110-base at 90e2925 -> logs/01-baseline-full-venv.txt |
| 2026-11-30 | red | logs/02-red-new-files-venv.txt: 63 failed, 2 passed, 2 collection errors. Reasons: script missing ("daolab-restore.py is not written yet"), playbook missing, `cannot import name 'dputransport'`. The 2 passes: the sudoers scan (a guard, green at BASE by design) and test_a_lab_login_without_a_uid_fails (vacuous: the playbook was missing). The latter was tightened before green to require the fixed message "snapshot stage: no uid for the lab login"; no expectation was relaxed. |
| 2026-11-30 | build | Code written: daolab-restore.py, dputransport.py, snapshot_stage.yml, runner/engine/models/config/.env.example. Fixes found while iterating (each re-run by file): compression shape check moved so the ciphertext is always deleted; on a gzip/tar format error the script now reads age to EOF for its real rc (it was killing age, which misreported age_failed); two test-helper bugs (a duplicate `mode` kwarg in the archive builder, `dpu_root` passed to MockRunner's constructor) fixed in the helpers. No expectation changed. |
| 2026-11-30 | green | logs/03-green-new-files-venv.txt: 173 passed, 0 skipped (real age and real ansible-playbook). Unlogged sanity run of 12 related existing files: 394 passed. |
| 2026-11-30 | baseline | logs/01-baseline-full-venv.txt: 2356 passed, 4 skipped (playwright, 3x sshd), 0 failed in 23:01 at 90e2925. /tmp/b110-base removed. |
| 2026-11-30 | build | A staging command was denied (its `git add` list named the example settings file); I stopped and reported. Akshay made the script 100755 and staged the 12 files himself. |
| 2026-11-30 | final | A logs/04-final-A-full-venv.txt: 2532 passed, 4 skipped (= 2356 + 173 new + 3 existing tests parametrized over the job kinds: test_jobs x2, test_recovery x1). B logs/05-final-B-ansible-files-venv220.txt (ansible-core 2.20.11, 29 ansible files + tests/dpu/test_restore.py): 1557 passed, 1 skipped (sshd). C logs/06-final-C-dpu-py310.txt (Python 3.10.12, tests/dpu, --confcutdir): 357 passed. Run in parallel. |
| 2026-11-30 | patch | logs/07-apply-check.txt: staged diff --check clean; B110-restore.patch sha256 52b24e6f3253205b060c3c7eb049d2c5d825ac382a2fe33ad8a19629c5b1ed7a; tree 1b84cabebf52f0e3fc81d30ebfc1677434c45a13; fresh /tmp/b110-apply at 90e2925, git apply --index -> TREE MATCH; worktree removed. COMMIT_MSG.txt drafted (subject 68 chars). |
