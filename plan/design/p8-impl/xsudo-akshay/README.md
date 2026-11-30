# X-PATH evidence (started as X-SUDO; the folder, worktree and branch keep the name `xsudo`)

In the real-runner tests, the fakelab commands now come before whatever sits beside
ansible-playbook. The passwordless-sudo explanation was wrong, and no marker was built
(FINDINGS.md sections 1-7). FINDINGS.md section 8 is the harness check.

Base `0b4927ffe59a58167fff6ace080e0c97a6af01c4`. Two files are staged; nothing is committed.
Python 3.12.13. CAN_BECOME is False in every log that records it; runs with become on were not done.

| # | Stage | Where | Result | Log |
|---|---|---|---|---|
| 0a | The named test at BASE, become off | worktree, .venv (2.21.6) | 1 passed | logs/stage0-named-test.txt |
| 0b | First PATH probe | same | **faulty probe** (AttributeError); not evidence, kept unchanged | logs/stage0-path-shadow-probe.txt |
| 0c | Second PATH probe, become off | same | 1 failed, `['vm:daolab-r12-sink']` | logs/stage0-path-shadow-probe-2.txt |
| 1 | Baseline, full suite | /tmp worktree at BASE, .venv | 2532 passed, 4 skipped | logs/01-baseline-full-venv.txt |
| 2 | Red: new test, old fixture | worktree, .venv | 2 failed, both `['vm:daolab-r12-sink']` | logs/02-red-old-fixture-venv.txt |
| 3 | Green: new and touched files | worktree, .venv | 21 passed | logs/03-green-new-touched-venv.txt |
| 4 | Final A: full suite | worktree, .venv | 2534 passed, 4 skipped | logs/04-final-A-full-venv.txt |
| 5 | Final B: test files that mention ansible | worktree, .venv-220 (2.20.11) | 1515 passed, 1 skipped | logs/05-final-B-ansible-files-venv220.txt |
| 6 | Patch, whitespace check and tree | fresh /tmp worktree at BASE (removed) | TREE MATCH; `--check` clean | logs/06-apply-check.txt |

- Final C (tests/dpu on Python 3.10) was not run: no DPU script or tests/dpu file changed.
- Stages 4 and 5 ran at the same time, on a busy machine. For both, the background wrapper
  reported exit code -1. Both logs are complete: pytest's summary, `rc=0` and an end timestamp.
  Neither run was repeated. The cause of the -1 is not known.
- Stages 2 and 3 ran while the baseline was running in its own /tmp worktree.
- The stage 0 probes used a temporary plugin outside the repo. Probe 2's log includes its source.

| Item | Value |
|---|---|
| Patch | XPATH-runner-path-fakes.patch, sha256 `ec2a65a052dea44863a95977948c683af31b74e3819df1aad1ba76750c072858` |
| Tree (`git write-tree`) | `d6b97dd679a643220c291c4bc47acfdcaff2d66c` (TREE.txt) |
| Commit message | COMMIT_MSG.txt |

Open: Rama's read-only check output has not been received. It will be added in the PR if it is sent.
