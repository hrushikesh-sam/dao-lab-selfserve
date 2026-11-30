# B-112b-2, Stage 0 findings (read-only; nothing in the worktree was changed)

- Worktree `~/b112b2`, branch `b112b2`, clean.
- **BASE = `0b4927ffe59a58167fff6ace080e0c97a6af01c4`** (merge of PR #25, B-110). All file:line below are at BASE.
- `.venv`: Python 3.12.13, ansible-core 2.21.6. `.venv-220`: Python 3.12.13, ansible-core 2.20.11.
- No test was run in Stage 0. The baseline run is the first step of Stage 1.
- `plan/10-backend-tasksheet.md` has no B-112 row (grep: 0 hits). The sources used are
  `snapshot-design.md` §8, `p8-task-breakdown.md`, and design v1.1 as held in the local ref
  `origin/akshay-p8-gate` (not fetched).

## 0. Where the spec and the code disagree (rule 13)

| # | Spec | Code at BASE | Effect |
|---|---|---|---|
| **C-1** | Run the checker through DpuTransport | `run_root` accepts only a `{"status","reason","files"}` JSON report (`dputransport.py:85-104`, called at `:126`). Checker output (`tripwire:...`) always gives `dputransport:bad_report`. It also runs `-I` without the README's `-B` (`:246`) | **`service/dputransport.py` must change, and it is not in FILES** → Q-1 |
| **C-2** | Accept/re-baseline through the approvals **hook table** | Hooks run inside `decide()` (`approvals.py:149-154`), which only the **API process** calls (`api.py:821`). `api.py:26-27` imports neither engine nor tripwire, so a `register_effect` call in engine.py would never be seen there. Nothing calls `register_effect` at BASE | Execute in the engine instead, with the DDL §3.6 CAS, as `keys.execute_due_resets` does (`keys.py:123-165`) → Q-2 |
| **C-3** | Baseline file name | README and the B-112 file list: `synthetic-<hw_class>.json`. Q-BASELINE: `deploy/tripwire/<hw_class>.json`. Design:49: `tripwire-<hw_class>.json`. The format is closed and has no synthetic/production field, so **only the file name can tell them apart** | → Q-3 |
| **C-4** | "Audit class, count and baseline version only" (task, design:49) | The README and breakdown item 1 also want the baseline's sha256 in the audit trail | → Q-4 |
| **C-5** | Lifts only after a clean re-run (design:49, :101) | DDL §4.4 says a tripwire quarantine "lifts on a two-admin accept" | Both hold if an accept only changes what the **next run** reports. Approval alone never frees a setup |
| **C-6** | Accept needs two admins | Force-clean `skip_verify` lets **one** admin release the reservations and free the setup without a run (`api.py:685-696`). It is refused only on snapshot-enabled setups (`:672`) | A one-admin bypass of the tripwire elsewhere. `api.py` is not in FILES → Q-9 |

## 1. Delivery: DpuTransport, with the checker staged and the baseline on stdin

**Simply:** Ansible copies the checker to a root-only folder on the board. The controller then runs
it over the ssh path B-110 built and sends the baseline straight into it.

Compared with `ansible.builtin.script`:

| | DpuTransport (chosen) | ansible.builtin.script |
|---|---|---|
| Baseline | stdin only, never a file on the DPU (Q-BASELINE) | `script` has no stdin option, so the baseline has to be a file on the DPU |
| Output | captured in memory and parsed; only parsed items go further | the runner writes event stdout to job.log (`runner.py:742-745`) and ansible-runner stores the events. Collect output would need `no_log` everywhere |
| Failures | fixed codes | raw msg/stderr/stdout tails become step details (`runner.py:754-760`) |
| File list | `tripwire_stage.yml` | also needs a play to run the script. `verify_clean.yml` is not in FILES |

- **sudo:** the transport needs `sudo -n`. The prep notes (F9) and `docs/sdp-blocker.md:116` say it
  works for `dao-test`, and B-110's FINDINGS records Akshay's board check. The older session note
  (§4.6) says sudo asks for a password. I did not check the board. If `sudo -n` ever fails, the
  result is "could not verify" and the setup is quarantined.
- **Staging** (`playbooks/tripwire_stage.yml`, new): strict check of `daolab_dpu_root`, then remove
  `<root>/var/lib/daolab/tripwire` (if it is a planted link, only the link goes), recreate it 0700,
  copy the checker 0600 (`no_log`), compare its sha256 with the controller's file, and fail with
  fixed messages only. It is redone before every run. The directory is in no tripwire class:
  `daolab` covers `etc/daolab` only (`daolab-tripwire.py:439-440`).
- **Arguments:** `--mode check` or `--mode collect`; both pass `ARG_RE`. Tests add `--root`/`--proc`
  through `LocalTransport(extra_args=...)`. Check and collect use the same path, so the transport's
  own processes look alike in both.
- **Timeout:** a 300 s constant. No new setting beyond `tripwire_dir`.
- **Strict result:** rc 0 with output `parse_output` accepts. Everything else (rc 255, rc 2, timeout,
  bad output) means "could not verify", which is **not clean**.

## 2. Where the step goes

A new engine helper runs verify_clean and then the tripwire. It replaces all six verify calls:

| Path | Calls replaced | Audit row that gains the tripwire field |
|---|---|---|
| `_run_cleanup` | `engine.py:371`, and `:377` in the reconcile loop | `:395` |
| `_run_reconcile` | `:405` | `:416` |
| `_run_cleanup_snapshot` | `:481`, and `:487` in the loop | `:502` |
| `_run_reconcile_snapshot` | `:514` | `:526` |

- In snapshot mode the check comes after the wipe and before the prune and the finish. That matches
  design §6 steps 7, 8 and 9.
- Items are added to `RunResult.residue`. `_is_clean`, the reconcile loop, `_quarantine_setup` and
  `_maybe_free_setup` (`:339-364`) **do not change**. A hit therefore triggers the existing reconcile
  loop, where A.1 can clear a leftover otel link.
- If verify_clean could not run (not ok, no residue), the tripwire is skipped: the result is already
  not clean. If verify_clean found residue, the tripwire still runs and its items are added.
- **hw_class** is the DPU's recorded class, `resources.hw_class` of the first DPU: the query in
  `scheduler.py:156-161`, the row `models.set_dpu_hw_class` writes (`models.py:110-119`). It is not
  `ctx["hw_class"]`, which is the **use case's** class (`models.py:458`) and can be empty.
- **No baseline file** (or no hw_class): no staging, no job step, no new audit key. The only additions
  are a new counter `TickResult.tripwire_skipped` and a warning with a count. The setup is freed as
  today. tb-01 is in this case: the only baseline at BASE is `synthetic-test.json` (class `test`),
  and the use cases' class is `sdp-pf1-vf8`.
- **A baseline that exists but can't be used** (unreadable, invalid, wrong class), or a runner with no
  tripwire method: **not clean**. It is never treated as "no baseline".
- Runner: new optional `tripwire_check` and `tripwire_collect` on AnsibleRunner and MockRunner. The
  one new job step is `check_tripwire`, the name already in `runner.py:99`; its detail is the items
  or `tripwire:ok`. The staging tasks are not named `step:`. A staging failure would still make a
  failed step (`runner.py:758-760`), with fixed text only.
- `load_baseline` returns the document and its sha256, not the bytes. I will add a function in
  `service/tripwire.py` that also returns the exact bytes it checked, so the file is read once and
  those bytes are what is streamed.

## 3. Accept and re-baseline, with no migration

**Simply:** the approval row says *which class of board*. The audit log already says *what was
found*. Together they identify the finding, so no new column is needed.

1. When a check ran, the cleanup/reconcile audit detail gains
   `"tripwire": {"hw_class": ..., "baseline_version": N}`. The items are already in its `residue`
   key. Without a check the key is absent.
2. `approvals.request` writes an `approval_request` audit row in the same transaction as the approval
   (`approvals.py:104-109`). Audit ids are ordered, so **the finding is the newest engine
   cleanup/reconcile row for that hw_class that has tripwire items and an id below that
   `approval_request` row's id**. Later findings can't be swapped in. One-second timestamps don't
   matter.
3. **When it is used:** the first run for that hw_class after the approval where verify_clean itself
   is clean and the check returned a result. The engine runs the DDL §3.6 CAS (`executed_at`) and
   writes the audit rows in one transaction, before any item is ignored. **That run uses up the
   approval whether or not it matches.** Otherwise a stale approval would block the hw_class for
   good: the one-open index also covers approved, unexecuted rows, and the only cancel
   (`cancel_by_owner`) is for key and home holds. A crash after the commit loses the accept (two
   admins ask again); it can never be used twice.
4. **Accept** ignores an item only if class, count **and** baseline version equal the finding's, and
   (Q-5) the run is for the same reservation. Other items stay and still quarantine. If nothing is
   left, the run is clean and the setup is freed the usual way.
5. **Re-baseline** uses the same match, but every current item must match. Then: collect with version
   N's own ignore globs, and `build_baseline(..., N+1, ...)`. Before writing, the controller checks
   that **the per-class difference between N and the new collect equals the approved counts**, so a
   change of a different size since the request is refused. It keeps N as
   `synthetic-<hw_class>.v<N>.json` (exclusive create; an existing file with other bytes is refused),
   writes N+1 to a temp file in the same directory, fsyncs, and does `os.replace`, inside the CAS
   transaction. Then it **checks again against N+1**; only a clean result frees the setup.
   - A failed write rolls the CAS back, so the approval stays open.
   - A crash between `os.replace` and COMMIT leaves N+1 on disk with the approval open. The next run
     sees another version, uses the approval up and writes nothing. That crash leaves no audit row
     for the write itself.
   - **Production baseline:** refused at execution. The approval is used up, nothing is written, and
     a fixed code is logged. Refusing it at approval time needs the API process (C-2).
6. **Audit:** one `tripwire_accept` or `tripwire_rebaseline` row per class, with detail exactly
   `{class, count, baseline_version}` (for a re-baseline, the new version). An approval used up with
   no effect gets one row with class null and count 0. The approval id goes in `object_id`, not in
   the detail. The engine's `_audit` helper adds job and attempt to the detail (`engine.py:286-289`),
   so I will call `models.audit` directly. `models.py:528-536` has neither action, so both are added.
7. **Two different admins:** enforced today in `decide()` (`approvals.py:127`) and by the table's
   CHECK. Tests cover both actions.

**Limit for Rama:** a count is not an identity. If one finding is swapped for another of the same
class and count, it still matches, because the fingerprints are not stored. Q-5 narrows this to the
same reservation. And an accept works once: if the difference stays on the board, the next booking's
cleanup reports it again.

## 4. Part A: the playbooks

### A.2 The exact cleanup.yml:32 change (shared with A.1)

`cleanup.yml:31-34` is removed. This goes into `roles/otel_agent/tasks/remove.yml`, before the
config removal, so cleanup and reconcile both run it:

```yaml
- name: the agent is stopped and disabled (a missing unit is fine)
  become: true
  ansible.builtin.shell: |
    u={{ otel_agent_unit }}.service
    systemctl stop "$u" >/dev/null 2>&1; rc=$?
    # 5 = the unit is not loaded
    [ "$rc" -eq 0 ] || [ "$rc" -eq 5 ] || exit 10
    # no unit file: nothing to disable (a broken systemd has already failed the stop)
    systemctl cat "$u" >/dev/null 2>&1 || exit 0
    systemctl disable "$u" >/dev/null 2>&1 || exit 11
  register: _otel_off
  changed_when: false
  failed_when: false
```

The failure is reported **at the end**, by a new last play on `r_dpu` in cleanup.yml and a last task
in reconcile.yml's DPU play:

```yaml
- name: the otel agent was stopped and disabled
  ansible.builtin.fail:
    msg: "otel agent: {{ 'stop' if _otel_off.rc == 10 else 'disable' }} failed"
  when: _otel_off.rc | default(0) != 0
```

- **Why not fail on the spot:** the board is the only host in that play. If it fails there, Ansible
  ends the run before the app cleanup and the VM destroy, which is worse than today.
- **Why not `ignore_errors`:** the runner drops those events (`runner.py:751`), so no step would
  appear. With the final `fail`, the job gets a failed step, and the audit shows `cleanup_ok: false`
  (or `reconcile_ok: false`). The engine still decides from verify_clean and the tripwire, as today.
- **Why `stop` and `disable` separately:** if the user deleted the unit file, a single
  `disable --now` can fail before it stops a running agent. A separate `stop` still works on a loaded
  unit. With the file gone, `disable` is skipped and a dangling enable link can stay; the `boot`
  class reports it if it is not in the baseline.
- **If an earlier play fails** for all its hosts (for example the VM destroy), the final report may
  not run. The earlier failure is then the visible one.
- **On a real systemd:** the return codes of `stop` and `cat` for a missing unit could not be proved
  with the fake systemctl (it returns 0 for such a `stop`, `fakelab.py:254-287`). Akshay checked them
  on the board by hand (see §9).
- The harness is enough: the fake `systemctl` supports stop, cat and disable. The stop/disable
  failure and rc 5 tests put a small wrapper in the test's own bin dir. `tests/fakelab.py` does not
  change.

### A.1 Reconcile
`reconcile.yml:65-68` already includes `remove.yml`, so it gets the stop and disable, plus the final
report task. `test_reconcile_removes_the_otel_config...` leaves out `boot` today
(`test_playbooks_cleanup_residue.py:262-273`). It keeps its expectations; a **new** test compares
`boot` as well, using the existing FIRST_BOOKING ignore for the steady unit file.

### A.3 Stale restore ciphertext (cleanup.yml only)
In play 1, under `{{ daolab_dpu_root | default('') }}/var/lib/daolab/restore`: a strict prefix check,
then `stat` with `follow: false`. Only if it is a real directory: find `*.age` (not recursive, hidden
files included, directories skipped) and delete each one; a link goes, its target stays. The output
is a count only.
- If `restore` itself is a planted link, nothing in it is deleted, so cleanup can't be steered into
  another directory such as `capture/`. A linked parent directory is not covered.
- A failure here is also reported at the end, so it can't stop the app cleanup.
- It can't race a restore: both kinds are in `MUTATING_JOB_KINDS` (`models.py:597`), and the engine
  runs one of those per setup at a time.
- `Lab.run` already sets `daolab_dpu_root` under tmp_path (`test_playbooks.py:122`).

## 5. Settings
`tripwire_dir` is **missing** (`config.py:12-63`). I will add `DAOLAB_TRIPWIRE_DIR`, default
`./deploy/tripwire`. It is a path, so the secret-settings rule does not match it.
`tests/test_config.py:92-96` fails unless `.env.example` lists every setting, so that file changes
too. **Under rule 11 I will stage nothing**, give Akshay the full `git add` list, and stop until he
says staged.

With that default, a re-baseline writes into the git checkout. For real use, point the setting at a
directory outside the checkout that the engine can write.

## 6. Test plan (red first)
- **`tests/test_engine_tripwire.py`** (MockRunner): hit → quarantine and residue; clean re-run →
  free; no baseline → skipped, counted, freed, same steps and audit keys as today; invalid baseline,
  bad output, transport error, or no runner method → not clean; all four job paths. Accept: exact
  match ignored once, then reported again; another class, count, version or reservation still
  quarantines; a finding made after the request is not accepted; approval alone frees nothing.
  Re-baseline: N+1 written and N kept byte for byte; refused for production or when the collect
  differs from the approved counts; a failed write leaves the approval open. Same admin refused for
  both actions. Audit details have exactly three keys.
- **Safe output:** planted names and collect fingerprints are absent from caplog, a DB dump, job
  dirs, argv, env and extravars. The baseline bytes appear only on stdin. The tripwire path handles
  neither S nor a nonce. A.3 touches ciphertext files, so its test also puts a fake S-shaped value,
  built at runtime, in a stale file and checks that the playbook output does not contain it.
- **`tests/test_playbooks_tripwire.py`:** staging modes, sha256, planted link replaced, fixed failure
  text; then the **real checker** through LocalTransport against a fake board: clean, planted items,
  collect.
- **`tests/test_playbooks_cleanup_residue.py`** (extended): reconcile stops and disables the agent;
  stop and disable failures show up while the app cleanup still runs; a missing unit passes; stale
  `.age` files go, other files stay, and link targets stay.
- **Runs:** baseline, red, green, then the final A and B in parallel. C (Python 3.10) only if
  tests/dpu or a DPU script changes; neither is planned.

## 7. Risks
- **False quarantines:** `proc` and `tmp` change by themselves (timers, apt, sessions). A hw_class
  with a real baseline may be quarantined often. Production baselines are still Rama's (OPEN).
- **Tampering:** the user was root. A process that survives cleanup can alter python3 or the staged
  checker between the sha256 check and the run. This is detection only, as the README says.
- **Memory:** a tampered board could send very large output. `subprocess.run` buffers all of it, as
  for the restore. The new method (Q-1) should read at most 16 MiB and then stop the process.
- **Time:** each check adds one short playbook and one ssh run, up to 3 times per cleanup job with
  the default 2 reconcile attempts. Not measured on the board; it has to fit `DAOLAB_CLEANUP_MIN`.
- **Shared hw_class:** another setup's run can use up an approval. With Q-5 it then has no effect
  there, and the admins ask again. There is one setup today (`setups/tb-01.yml`).

## 8. Questions (each with a default)

| # | Question | Default |
|---|---|---|
| **Q-1** | **Needs a yes: add `service/dputransport.py` to FILES?** It would gain a `run_root_text(script, args, stdin, timeout) -> (rc, bytes)` method on both transports: same argument checks, host key check, env and `sudo -n`, plus `-B` and the 16 MiB limit; it logs only the rc. `run_root` and the restore would not change. Its tests would go in the two new test files | **Yes.** I will not start part B's delivery without it. The fallback inside FILES is a separate subprocess in `service/tripwire.py` built from `SshTransport.argv()`. It repeats security checks and leaves out LocalTransport, so I advise against it |
| **Q-2** | Execute approvals in the engine, not through the hook table (C-2)? | Yes: `approvals.request`/`decide` unchanged, no hook registered |
| **Q-3** | Baseline names (C-3) | `synthetic-<hw_class>.json` = synthetic; `<hw_class>.json` = production. If both exist, production is used, and re-baseline is refused whenever a production file exists. Q-BASELINE gives the second name to synthetic files, so **Rama should confirm** |
| **Q-4** | Put the baseline sha256 in the audit trail (C-4)? | No: the task and design:49 govern. Cost: an edit to a baseline file that keeps its version number leaves no trace in the audit trail |
| **Q-5** | Also require the **same reservation** for a match? This is stricter than "the next run for that hw_class" | Yes. Without it, an accept for one booking could hide another user's leftover with the same class, count and version |
| **Q-6** | Re-baseline only when the current findings equal the approved ones, as part of that run? | Yes. Otherwise whatever the next booking leaves behind could become the baseline |
| **Q-7** | May fixed codes (e.g. `tripwire: could not verify (bad_output)`) appear in logs and job errors? Part B says only items and `tripwire:ok` | Yes, fixed codes only (rule 9). Without one, a quarantine has no stated reason. Raw output never appears |
| **Q-8** | Report the otel and ciphertext failures at the end of the run (§4)? | Yes |
| **Q-9** | One-admin `skip_verify` bypass (C-6) | Leave `api.py` alone and list it under "For Rama" as a follow-up |
| **Q-10** | Add `deploy/tripwire/README.md` to FILES? It says "Nothing calls the tripwire yet" and that B-112b records the sha256; both would be wrong after this task | Yes, those statements and the file naming only. If no, it becomes a follow-up |

**Stage 0 stopped here for review.** Q-1 needed an explicit answer because it changes the file list, and so did Q-10. Q-3 and Q-5
were the ones to check with Rama. The answers are in §9.

## 9. Review answers (Akshay, 30 Nov; they govern)

- **Defaults accepted** for Q-2, Q-4 and Q-6 to Q-9, except where a line below says more.
- **Board check:** Akshay checked `systemctl stop` and `systemctl cat` on a missing unit by hand, on
  the DPU.
- **Q-1: yes.** `service/dputransport.py` is added to FILES: one new raw-output method with the same
  security checks and a 16 MiB limit. The restore's `run_root` is unchanged. Both are tested.
- **C-2 (hook table):** the engine executes approved tripwire requests, as for lost-key resets.
- **Q-3:** `synthetic-<hw_class>.json` (synthetic) and `<hw_class>.json` (production). An FYI under
  "For Rama", not a blocker.
- **Q-5:** an accept counts only for the same reservation. It is stricter than the spec; the commit
  message says why.
- **Q-10: yes.** `deploy/tripwire/README.md` is added to FILES and updated.
- **C-6 / Q-9 (`skip_verify`):** a **MUST** under "For Rama": refuse a `skip_verify` force-clean when
  the residue contains `tripwire:`, on any setup. `api.py` is not changed here.

## 10. How the build differs from the plan above

- The runner has one method, `tripwire(mode=check|collect)`, not two.
- Re-baseline: if the collect fails, the approval is used up with no effect, like any other
  non-match. Only a failed write leaves it open.
- After a successful re-baseline, any other open approval for the class waits for the next run.
- A.3 is one shell task (`find ... -delete` in a real directory only) and prints only a count. The
  "strict prefix check" is the task's `when`, so a bad test prefix skips the task and fails nothing.
- Both end-of-run reports say `otel agent: stop failed` or `otel agent: disable failed`; cleanup.yml
  also says `restore ciphertext: removal failed`. If the task gave neither rc 10 nor rc 11, the text
  is `otel agent: cleanup failed`.
