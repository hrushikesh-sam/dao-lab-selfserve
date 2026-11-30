# B-112b-2 progress

Log headers record UTC. This table uses the local (IST) date on which each step started.

| When | Stage | What |
|---|---|---|
| 2026-11-30 | 0 | FINDINGS.md written (read-only discovery at BASE 0b4927f). Stopped for review |
| 2026-11-30 | 0 | Review answers recorded in FINDINGS §9; differences between plan and build in §10. The Stage 0 paragraph on systemctl's return codes was reworded to leave out the values, as Akshay asked |
| 2026-11-30 | baseline | logs/01-baseline-full-venv.txt: full suite, .venv, /tmp/b112b2-base at BASE: 2532 passed, 4 skipped (playwright, 3x sshd), 0 failed, 26:31. Tests and code were written in ~/b112b2 while it ran; a check afterwards, from that worktree with the same venv, loaded `service` from /tmp/b112b2-base. Worktree removed |
| 2026-11-30 | red | logs/02-red-new-files-venv.txt, code unchanged: 15 failed, 16 passed, 52 errors. Reasons: no `tripwire_dir` setting, no `tripwire` method on either runner, no `DPU_TRIPWIRE_SCRIPT` (collection error for tests/test_playbooks_tripwire.py), audit actions missing, the cleanup gaps. Because of the collection error and the fixture errors, most new tests did not reach their own assertions in this run. The 16 passes: the 12 existing residue tests and 4 new guards that already hold at BASE (cleanup already stops and disables the agent; reconcile with a missing unit; a planted restore-dir link is not followed; only the test baseline is shipped) |
| 2026-11-30 | build | The first engine edit script stopped at its own uniqueness check before writing anything to engine.py (one anchor matched twice); the engine part was corrected and re-run. No test needed a fix and no existing expectation changed. One outdated docstring in test_playbooks_cleanup_residue.py was reworded. Unlogged runs: the 2 new files 88 passed; six related files 287 passed. The README was edited after those runs |
| 2026-11-30 | green | logs/03-green-new-files-venv.txt: the 3 new and touched test files: 111 passed, 0 skipped |
| 2026-11-30 | final | A and B in parallel. A logs/04-final-A-full-venv.txt: 2631 passed, 4 skipped, 0 failed (2532 + 88 in the new files + 11 in the residue file). B logs/05-final-B-ansible-files-venv220.txt (ansible-core 2.20.11, the 31 test files that mention ansible, new ones included): 1612 passed, 1 skipped (sshd). C not run: no file in tests/dpu and no DPU script changed. The baseline was still running, in its own worktree, when A and B started |
| 2026-11-30 | final | The 15 changed files were hashed before A and B started; after both finished, all 15 were unchanged and the file list was the same |
| 2026-11-30 | stage | Nothing staged: the example settings file is one of the 15. Waiting for Akshay to stage |
| 2026-11-30 | stage | Akshay staged the 15 files. The staged list, the staged contents and the files on disk all match the hashes taken before the final runs |
| 2026-11-30 | patch | logs/06-apply-check.txt: `--check` clean; patch sha256 1b959ef3f30bda4371df762323a46f7f798e5fbd149296663d201fe900e14394; tree 39b1e483fb0467b39c75c0bef34d688fa9260a00; fresh worktree at BASE, `git apply --index`: TREE MATCH; worktree removed. COMMIT_MSG.txt and README.md written; SHA256SUMS written last |
