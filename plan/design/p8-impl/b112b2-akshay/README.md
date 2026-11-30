# B-112b-2: run the tripwire after every cleanup and act on it (evidence)

Base `0b4927f` (the merge of PR #25). Branch `b112b2`. Nothing is committed or pushed: Akshay staged
the files, and commits and pushes them after Rama's review. Evidence location for the commit message:
branch `akshay-p8-gate`, `plan/design/p8-impl/b112b2-akshay/`.

Log headers record UTC. PROGRESS.md uses the local (IST) date on which each step started.

## In short

After every verify_clean, the engine runs the tripwire checker on the board if the DPU's hw_class has a
baseline. Findings quarantine the setup, and a later clean run frees it. A check that gives no result is
not clean. With no baseline, the check is skipped and counted, and the setup is freed as before. Two
admins can accept a finding once, or replace a synthetic baseline; the engine does this in the next
eligible run. The part A cleanup changes (otel agent, stale restore ciphertext) apply to every setup.

The decisions are in FINDINGS.md §9, and the differences between the plan and the build are in §10.

## Stages

| # | Stage | Environment | Scope | Result | Log |
|---|---|---|---|---|---|
| 0 | Discovery (read-only) | none | reading at BASE | FINDINGS.md; review answers in §9 | FINDINGS.md |
| 1 | Baseline | fresh worktree at BASE, Python 3.12.13, ansible-core 2.21.6 | full suite | 2532 passed, 4 skipped | logs/01-baseline-full-venv.txt |
| 2 | Red | code unchanged, 3.12.13 / 2.21.6 | the 3 new or extended test files | 15 failed, 52 errors, 16 passed | logs/02-red-new-files-venv.txt |
| 3 | Green | 3.12.13 / 2.21.6 | the same 3 files | 111 passed | logs/03-green-new-files-venv.txt |
| 4A | Final, full suite | 3.12.13 / 2.21.6 | full suite | 2631 passed, 4 skipped, 0 failed | logs/04-final-A-full-venv.txt |
| 4B | Final, ansible floor | 3.12.13 / 2.20.11 | the 31 test files that mention ansible | 1612 passed, 1 skipped, 0 failed | logs/05-final-B-ansible-files-venv220.txt |
| 4C | Final, DPU Python | none | not run: no DPU script or `tests/dpu` file changed | none | none |
| 5 | Patch and tree | the index; a fresh worktree at BASE | `git apply --index` | TREE MATCH; `--check` clean | logs/06-apply-check.txt |

- 2631 = 2532 + 88 (the two new files) + 11 (new tests in the residue file). The skips are the same as in
  the baseline: playwright, and sshd three times (once in B).
- Most new tests stopped at the missing setting or at an import error in the red run, so they did not
  reach their own assertions there. PROGRESS.md lists the reasons and the 4 new guards that already held.
- Nothing was run against the real board. The ssh side of the new transport method is tested by its argv
  only; the real checker runs locally, through LocalTransport, on a fake board.

## The patch

| Item | Value |
|---|---|
| File | B112B2-tripwire-engine.patch |
| sha256 | 1b959ef3f30bda4371df762323a46f7f798e5fbd149296663d201fe900e14394 |
| Tree (`git write-tree`) | 39b1e483fb0467b39c75c0bef34d688fa9260a00 (TREE.txt) |
| Files | 15 (2053 insertions, 51 deletions); 3 new files, mode 100644 |

`service/dputransport.py` and `deploy/tripwire/README.md` were added to the task's file list in the
review (Q-1, Q-10).

Staged by Akshay:

```
git add .env.example deploy/tripwire/README.md \
  playbooks/cleanup.yml playbooks/reconcile.yml \
  playbooks/roles/otel_agent/tasks/remove.yml playbooks/tripwire_stage.yml \
  service/config.py service/dputransport.py service/engine.py \
  service/models.py service/runner.py service/tripwire.py \
  tests/test_engine_tripwire.py tests/test_playbooks_cleanup_residue.py \
  tests/test_playbooks_tripwire.py
```

## Files in this folder

- FINDINGS.md: Stage 0, the review answers (§9), and the differences between plan and build (§10)
- PROGRESS.md: what happened, in order
- COMMIT_MSG.txt: the commit message
- B112B2-tripwire-engine.patch, TREE.txt
- logs/: the runs in the table above
- SHA256SUMS: written last; check with `sha256sum -c SHA256SUMS`
