# B-111b: Stage 0 findings (read-only)

BASE = `ad8ffa86d3dc43602691629ae65f003046d60db0` (branch b111b, the merge of PR #28; not fetched).
Working tree clean. Nothing in the repo was changed and no test, playbook or script was run.
Line numbers are at BASE.

## 1. Simply

At the end of a slot, the save should also keep the board's recorded settings (the "profile") in
hdr.json. After a restore, those settings are put back BEFORE the job says "succeeded". If that does
not work, the home stays restored, the job fails, and the setup is quarantined.

The code for this fits the FILES list. Three existing assertions in two other test files do not (§3).

## 2. Facts

### Capture
- F1. `AnsibleRunner.capture` (`service/runner.py:868`) passes four snapshot vars and never
  `daolab_profile_enabled`. `snapshot_capture.yml:175-179` runs the profile task only when that is true
  and the home was saved. So `profile` can exist only in a `saved` report.
- F2. `snapshots.check_report` (`service/snapshots.py:178`) wants exactly `REPORT_KEYS` (`:48`), in order.
  `save` calls it at `:410`. `header` (`:220`) always writes `"profile": None` (`:226`).
- F3. `engine._context` puts `snapshot_enabled: True` in the context only for an enabled setup. The save
  also runs only there (`_run_cleanup_snapshot`, `_run_reconcile_snapshot`). The runner can use the same
  key for the flag, as `verify_clean` already does. Flag off = no new extra var.
- F4. `profile_capture.yml` checks only the profile's top-level keys and the schema name. The full check
  is `_valid` in `playbooks/files/daolab-profile.py`. That is a DPU script, so the controller needs its
  own copy of the rules, with a test that compares the two on the same inputs.

### Restore
- F5. The success point is in `_run_restore` (`service/engine.py:846`): on `restored` and rc 0 it calls
  `_finish` (`:904`) and audits in one transaction. The B-110 hook (`:906`, a `pass`) comes AFTER that,
  behind `RESTORE_REPLAY_ENABLED = False` (`:718`). It has to move before the `_finish`.
- F6. Step marker: `RESTORE_STARTED` (`:717`) is recorded at `:890`, just before the DPU run. A rerun job
  that finds it (`:848`) goes straight to `_restore_incomplete` with no DPU contact. The replay comes
  later in the same job, so this marker already covers a crash during it.
- F7. Recorded steps count as job activity for crash recovery (engine.py header, B-26). The restore may
  use up to `restore_timeout_sec` with no step, and then the replay starts. A `replay_started` step
  before the replay refreshes the activity time and shows where a crash happened.
- F8. `_restore_incomplete` (`:819`) sets the residue and the job error
  `residue after restore: restore_incomplete:<public_id>`, and quarantines the SETUP only (Q-5).
- F9. `_restore_header` (`:743`) checks hdr.json's keys (`_HEADER_KEYS`, `:725`), not the profile content.
- F10. `S` is dropped in the `finally` before the result is handled, so it is out of scope by the replay.

### The use case comparison
- F11. The booking's use case is `uc["name"]` from the reservation's `usecase_id`
  (`models.reservation_context`, `service/models.py:442-456`). `AnsibleRunner.extravars` passes it as
  `usecase`, `profile_replay.yml` as `--usecase`, and the script compares it with the PROFILE's own
  `usecase` (`_replay` in daolab-profile.py).
- F12. The profile comes from a board its user was root on. hdr.json's `usecase` is the controller's value.
  The save can require the profile's `usecase` and `hw_class` to equal the controller's (Q5).

### Delivery and sign-off
- F13. `_play(files=...)` (`service/runner.py:755`) writes JSON to a 0600 file in the runtime dir, passes
  only its path, and removes it after the run. Its name prefix is `daolab-vmids-` (`:814`, `:954`), which
  is misleading here, but the startup sweep already cleans that prefix (`:1005`).
- F14. `extravars` already sends `allow_destructive_changes` (`:750`) to EVERY reservation playbook, from
  `DAOLAB_ALLOW_DESTRUCTIVE` (`service/config.py:111`). The replay therefore gets it with no new code.
- F15. With the sign-off off, `profile_replay.yml` fails before it writes a report, even when the use
  case differs. By the task's rule (failed run -> restore_incomplete), every restore with a non-null
  profile then quarantines the setup.

## 3. Blocker: three existing assertions pin the old behaviour (rules 2, 6, 13)

| # | Where (not in FILES) | What it requires | What the task requires |
|---|---|---|---|
| C1 | `tests/test_engine_restore.py:468-469` | for a null profile, the `snapshot_restore` audit has EXACTLY seven fields, none of them `replay` | a replay status field; null profile -> status `none` |
| C2 | `tests/test_engine_restore.py:503` | `engine.RESTORE_REPLAY_ENABLED is False` | the replay is on, and the hook has moved |
| C3 | `tests/test_playbooks_profile.py:159-164` | `git grep` finds no `daolab_profile_enabled` followed by `:` or `=` in inventory, playbooks or service | the runner passes it as true |

These were found by reading; no test has been run to confirm the failures.

C3's docstring says "B-111b enables it together with the controller's parser", so C3 was expected to
change here. Each could be kept green without editing it, but none of these is a safe default:
- C1: leave the field out when the profile is null. This goes against the task.
- C2: keep a constant that says False while the replay runs. This is misleading.
- C3: write the flag in a form the grep misses, such as `extra["daolab_profile_enabled"] = True`.
  This hides the change from a guard, so I will not do it.

Proposed edits, only these:
- C1: add `"replay": "none"` to the expected dict. The comparison stays exact.
- C2: delete line 503. The rest of the test stays: null profile -> success, and `replay` is never called.
- C3: still require zero hits in inventory and playbooks. In service, require exactly one hit, in
  `service/runner.py`. New runner tests prove that it is sent only with `snapshot_enabled`.

## 4. Plan (with the defaults in §6)

1. `snapshots.py`: a strict controller-side profile check. `check_report` takes `profile` as the last key,
   only when `saved`, and only null or a valid profile. `header` writes that value.
2. `runner.py`: `capture` sends the flag only with `snapshot_enabled`. Add `replay` to the protocol, to
   AnsibleRunner (through `_play(files={"daolab_profile_file": ...})`) and to MockRunner.
3. `engine.py`: after `restored` and rc 0, a non-null profile -> `replay_started` step, then the replay,
   and only then the finish and audit. `applied` and `skipped` succeed only with an ok run and a valid
   report. Anything else, including a runner without `replay`, -> `_restore_incomplete`.
4. `config.py` and the example settings file: no change; no new setting is needed.
5. Tests red first, in the three listed test files, plus the §3 edits if approved.

## 5. Risks
- R1. F15: whether sign-off is on at the Phase 9 controller decides whether replays can work at all.
- R2. The replay runs in a live slot. B-111a's limits (replay_roles, holder check) are unchanged.
- R3. Two copies of the schema rules can drift apart. The comparison test is there to catch that.
- R4. The fake sysfs proves our logic, not real driver binds. Those are B-114's board run.

## 6. Questions (each with a default, except Q1)

- **Q1. May I make exactly the three edits in §3?** No safe default, so this one stops the work.
- **Q2. "Never for other playbooks" (sign-off) does not match the code (F14).** Default: leave the shared
  extra vars alone (parity, rule 7) and add no new place that sends it. Limiting it to some playbooks
  would change existing behaviour and is a separate task. Rule 13 says to raise this, so it is asked
  together with Q1.
- **Q3. Sign-off off and a non-null profile (F15)?** Default: as the task says, restore_incomplete +
  quarantine. Listed for Rama.
- **Q4. A bad profile: `check_report` must refuse it, but a profile problem must never fail the save.**
  Default: both. `check_report` is strict. `save` first changes an invalid `profile` value to null and
  logs a fixed code. Any other extra key, or `profile` in a report that is not `saved`, is still `bad_report`.
- **Q5. A valid profile whose `usecase` or `hw_class` is not the controller's (F12)?** Default: null, as Q4.
- **Q6. A non-null, invalid profile in hdr.json at restore?** Default: `restore:bad_header`, before the
  ticket is taken, so nothing on the DPU changes.
- **Q7. Audit fields?** Default: `replay` in every `snapshot_restore` row: `none` (no replay ran), `applied`,
  `skipped`, `refused`, `partial`, `failed` (run failed without a refused or partial report),
  `bad_report`, or `interrupted` (crash after `replay_started`). When the replay fails, `status` stays
  `partial` as B-110 writes it, `files` is the restored count, and `reason` is a fixed replay code.
- **Q8. A crash after `replay_started`?** Default: the existing `restore_started` check decides (F6): no DPU
  contact, restore_incomplete + quarantine. The new step only sets `replay` to `interrupted`.
