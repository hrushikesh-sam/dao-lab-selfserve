# X-SUDO: Stage 0 findings (read-only) - STOPPED under hard rule 13

BASE = `0b4927ffe59a58167fff6ace080e0c97a6af01c4`, tree `1b84cabebf52f0e3fc81d30ebfc1677434c45a13`.
No file in the worktree was changed. Only test runs and scratch probes were done.

## 1. In short
The task assumes the named test needs working become. The evidence at BASE says it does not:
**it passes with become off, and no test here was found to need passwordless sudo.** The failure
reported from Rama's machine (only `vm:`) is reproduced exactly by a different cause: PATH order.
The marker would skip a test that passes without sudo. With DAOLAB_REQUIRE_SUDO=1 it would fail it.
It would also leave the PATH problem in place on any machine where `sudo -n true` works.

## 2. Evidence
| # | Fact | Source |
|---|---|---|
| E1 | With `CAN_BECOME` False, `test_real_verify_clean_and_reconcile_round_trip` at BASE: **1 passed** | logs/stage0-named-test.txt |
| E2 | B-110's final full suite ran on this laptop on the same tree (`1b84cabe`): **2532 passed, 4 skipped**. The skips listed in its logs are 3 x sshd and 1 x playwright, none about sudo. `CAN_BECOME` was not recorded in that log; E1 measured it False on this laptop today | ~/notes/b110/logs/04-final-A-full-venv.txt |
| E3 | The sudo failure A-1 fixed (become ON, sudo needs a password) returned **`[]`**, not `vm:` only. A-1 made the same test pass | ~/notes/akshay-fix/red-akshay-base.txt, green-akshay-base.txt |
| E4 | The three missing items come from tasks with **no `become`**: `check_sessions` (pgrep), `list active use-case app units` (systemctl), `check_ips` (ping) | playbooks/verify_clean.yml |
| E5 | The become task that runs in this test is `what ml-tvm left behind`; the expected list has no item from it. `check_home` also has become, but its play ends early when `daolab_snapshot_enabled` is off | playbooks/verify_clean.yml:94, :151; tests/test_ansible_runner.py (the expected list) |
| E6 | The runner puts the directory of `ansible-playbook` FIRST on PATH, ahead of the `lab` fixture's fakes | service/runner.py:773, `ansible_playbook_path()`; the `lab` fixture in tests/test_ansible_runner.py |
| E7 | Probe, become still OFF: stub pgrep/systemctl/ping that find nothing, placed beside `ansible-playbook`. Result: **`['vm:daolab-r12-sink']`**, the reported symptom | logs/stage0-path-shadow-probe-2.txt |

`logs/stage0-path-shadow-probe.txt` is the first attempt at E7. The probe itself was wrong (it
patched `runner.sys`, which does not exist; AttributeError). It is kept unchanged and is not evidence.

## 3. Likely cause on Rama's machine (inferred, not checked there)
If `ansible_playbook_path()` resolves to a system directory such as `/usr/bin`, the real pgrep,
systemctl and ping there hide the fakes. That happens with a system Python, or with a venv that has
no `ansible-playbook` when the one on PATH is in `/usr/bin`. `daolab-xo` exists only as a fake, so
`vm:` is still found. A venv's own bin directory has none of these commands, so it hides nothing.
- `Lab.run` (tests/test_playbooks.py) puts the fakes first, so it does not have this ordering.
- `test_real_orphan_sweep` uses the same fixture, but its VM listing uses `daolab-xo`.
- `sudo -n true` exiting 1 there is consistent with this cause too. It only selects become off,
  and E1 passes that way.
- Side effect to know about: with that PATH, these tests run the machine's REAL commands. The
  assertion fails before `reconcile` is called, so this test does not reach reconcile there.

Check for Rama. Run it with the same shell and Python as the failing run. It imports nothing from
the repo, changes nothing, and prints only paths and command names:

    python -c "import os,sys,shutil; h=os.path.join(os.path.dirname(sys.executable),'ansible-playbook'); b=h if os.access(h,os.X_OK) else shutil.which('ansible-playbook'); d=os.path.dirname(b or ''); print(sys.executable,b,[n for n in ('pgrep','systemctl','ping') if d and os.path.exists(os.path.join(d,n))])"

`['pgrep', 'systemctl', 'ping']` supports this cause. `[]` rules out this form of it; then the full
pytest output and the job log from that run are needed.

## 4. Tests to mark
**None found.** Reading: the only `CAN_BECOME` / `sudo -n true` switches in tests/ are in `Lab.run`
and `real_runner()`, and both turn become off. The other matches for become in the playbook tests
set it off explicitly. `tests/test_dputransport.py:195` sets it True in inventory data; that file
was not read in full. Running: E1 and E2. No per-test run with become forced off was done beyond E1.

## 5. Options
- **A (recommended): fix the harness order, no marker.** In the `lab` fixture of
  tests/test_ansible_runner.py, symlink ANSIBLE into `lab.bindir` and monkeypatch
  `runner.ansible_playbook_path` to return that link, so the fakes come first. Red: a new test
  using E7's stubs. Green: the same test, plus the named test. `service/runner.py` stays as it is
  (its order is there for the engine). No expectation changes, and no pyproject or CI change.
  This needs approval: it is more than "marker lines only", and the task would be renamed.
- **B: build the marker with nothing marked.** No test uses it, and Rama's failure stays.
- **C: build it as written and mark the named test.** Not recommended: laptops without passwordless
  sudo lose a test that passes today, and the PATH problem stays.

## 6. Questions
- Q1: A, B or C? **No safe default**: A is outside FILES, and B and C do not fix the cause.
  Recommended: A, after Rama's check.
- Q2 (only if B or C): where to register the marker? Default: `config.addinivalue_line` in
  tests/conftest.py, like `requires_age`. Adding a pytest section to pyproject.toml would make it
  pytest's config file, which can also affect the tests/dpu run.

## 7. Risks
- Section 3 is an inference until Rama runs the check. E7 proves this cause CAN produce the
  symptom, not that it did so there.
- For A: the link must still start the right venv's ansible. E7 ran through such a symlink on
  .venv (2.21.6); .venv-220 is untested.

---

# X-PATH addendum (Q1 answered: option A; task renamed X-PATH)

Sections 1-7 above are unchanged. Worktree, branch and notes folder keep the name `xsudo`.

## 8. Harness check at BASE (reading, not per-test runs)
The problem needs two things together: fake commands on PATH, and a real `ansible_runner.run`
started by `AnsibleRunner`. Only then does service/runner.py:773 put another directory ahead of them.
Found by grepping tests/ for `AnsibleRunner(`, `ansible_runner.run`, PATH edits and `bindir`, then
reading the candidates whose use was not clear from the grep line.

| Harness | Real runner + fakes on PATH? | Affected? |
|---|---|---|
| `lab` fixture, tests/test_ansible_runner.py (3 tests: verify_clean/reconcile round trip, orphan sweep, hung playbook) | yes | **YES, fixed here.** Only the round trip showed the symptom: the sweep's VM listing uses `daolab-xo`, and the hung playbook runs only `sleep` |
| `Lab.run`, tests/test_playbooks.py:129, and the tests that run playbooks through it | starts ansible-playbook directly, `PATH = bindir:...` | no, the fakes are first |
| `through_the_lab`, tests/test_engine_snapshot.py (`Hybrid(AnsibleRunner)`) | passes `run=`, which calls `Lab.run` with its own env | no |
| tests/test_ml_tvm.py:373 | builds its env itself, `PATH = lab.bindir:...` | no |
| `test_the_real_runner_persists_no_trace_of_the_secret`, tests/test_runner_secret.py:118, also called from tests/test_secret_env_scrub.py:59 | real runner, but no fakes; its play uses only debug and copy | no |
| tests/test_orphans_canary.py, test_vm_names_strict.py, test_vm_ids.py | `AnsibleRunner` only with a fake `run=`; the canary's playbooks go through `Lab.run` | no |
| tests/test_runner_snapshot.py, test_engine_restore.py, test_deploy_access.py | `AnsibleRunner` only with a fake `run=` | no |
| tests/test_pubkey_strict.py | `AnsibleRunner(...)` only for `.extravars()` | no |
| tests/test_daolab_seed.py:29 | fakes first on PATH; no AnsibleRunner match in the file | no |

**No other file needs the fix.**

## 9. The fix
- After the fixture sets PATH, it asks the unpatched `runner.ansible_playbook_path()` which
  ansible-playbook the runner would use, links that file into `lab.bindir`, and makes the resolver
  return the link. The same file runs, and runner.py:773 now puts the fakes' directory first.
- The regression test (tests/test_runner_path_fakes.py) uses the real resolver on a temp
  "system" directory, in two cases: ansible-playbook beside the interpreter, and only on PATH
  (the second also points `test_playbooks.ANSIBLE` at that directory). It only runs verify_clean.
  The stubs log their calls, and the test asserts that no stub ran and that each fake did.

## 10. Still open
Rama's read-only check output has not been received. What happened on that machine is still an
inference; the mechanism itself is reproduced here.
