# B-110 — restore a saved snapshot into /home/lab (evidence)

Base `90e2925` (origin/rama, the merge of PR #24). Worktree `~/b110`, branch `b110`. Nothing is
committed or pushed; Akshay stages, commits and pushes after Rama's review. Evidence location for
the commit message: branch `akshay-p8-gate`, `plan/design/p8-impl/b110-akshay/`.

Dates: each log header records UTC (`date -u`); PROGRESS.md uses the local (IST) calendar date,
30 Nov 2026.

## In short

A `restore` job takes the owner's ticket, checks that S matches the snapshot, stages the sealed
file on the DPU (snapshot_stage.yml), then runs the DPU root script daolab-restore.py over plain
ssh with S on its stdin only (service/dputransport.py). The script checks every tar member
without writing anything, then extracts with GNU tar and clears setuid/setgid. A refusal leaves
the home untouched. A partial restore quarantines the setup (not the slot's IPs). The decisions
are in FINDINGS.md §9.1; the commit message is COMMIT_MSG.txt.

## Stages

| # | Stage | Environment | Command / scope | Result | Log |
|---|---|---|---|---|---|
| 0 | Discovery (read-only) | — | reading at BASE | FINDINGS.md; review answers §9.1 | FINDINGS.md |
| 1 | Baseline | /tmp/b110-base at 90e2925, Python 3.12.13, ansible-core 2.21.6 | `pytest tests/` | 2356 passed, 4 skipped | logs/01-baseline-full-venv.txt |
| 2 | Red | ~/b110, code unchanged, 3.12.13 / 2.21.6 | the 4 new test files | 63 failed, 2 passed, 2 collection errors (script and playbook missing; `service.dputransport` missing) | logs/02-red-new-files-venv.txt |
| 3 | Green | ~/b110, 3.12.13 / 2.21.6 | the 4 new test files | 173 passed, 0 skipped | logs/03-green-new-files-venv.txt |
| 4A | Final, full suite | ~/b110, 3.12.13 / 2.21.6 | `pytest tests/` | 2532 passed, 4 skipped, 0 failed | logs/04-final-A-full-venv.txt |
| 4B | Final, ansible floor | ~/b110, 3.12.13 / 2.20.11 | 29 files that mention ansible + tests/dpu/test_restore.py | 1557 passed, 1 skipped | logs/05-final-B-ansible-files-venv220.txt |
| 4C | Final, DPU Python | ~/b110, Python 3.10.12 | `pytest --confcutdir=tests/dpu tests/dpu` | 357 passed | logs/06-final-C-dpu-py310.txt |
| 5 | Patch + tree | ~/b110 index; fresh /tmp/b110-apply at 90e2925 | `git diff --cached --binary 90e2925`; `git apply --index` | TREE MATCH; `--check` clean | logs/07-apply-check.txt |

The full-suite count: 2532 = 2356 (baseline) + 173 (new) + 3 existing, unchanged tests that are
parametrized over `models.JOB_KINDS` / `MUTATING_JOB_KINDS` and now also run for `restore`
(tests/test_jobs.py ×2, tests/test_recovery.py ×1). The skips are the usual playwright + 3× sshd
(B: 1× sshd).

## The patch

| Item | Value |
|---|---|
| File | B110-restore.patch |
| sha256 | 52b24e6f3253205b060c3c7eb049d2c5d825ac382a2fe33ad8a19629c5b1ed7a |
| Tree (`git write-tree`) | 1b84cabebf52f0e3fc81d30ebfc1677434c45a13 (TREE.txt) |
| Files | 12 (3537 insertions, 11 deletions); 1 new 100755 file (daolab-restore.py) |

Staged by Akshay:

```
git add .env.example service/config.py service/engine.py service/models.py service/runner.py \
  service/dputransport.py playbooks/files/daolab-restore.py playbooks/snapshot_stage.yml \
  tests/dpu/test_restore.py tests/test_dputransport.py tests/test_engine_restore.py \
  tests/test_playbooks_restore.py
```

## Files in this folder

- FINDINGS.md: Stage 0 discovery, the decisions (§9.1), follow-ups (§11)
- PROGRESS.md: what happened, in order
- COMMIT_MSG.txt: the commit message draft
- B110-restore.patch, TREE.txt
- logs/01..07
- SHA256SUMS: written last; check with `sha256sum -c SHA256SUMS`

Not included: no secret check is recorded here. Akshay writes his own SECRET-CHECK.md.
