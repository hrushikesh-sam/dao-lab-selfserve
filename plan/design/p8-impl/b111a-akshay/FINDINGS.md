# B-111a — Stage 0 findings (read-only)

BASE = `0b4927ffe59a58167fff6ace080e0c97a6af01c4` (branch b111a; equals the local `origin/rama` ref; not fetched).
Working tree clean. No tests, playbooks or scripts were run in Stage 0. Nothing in the repo was changed.
Line numbers are at BASE. "[kernel]" marks general Linux behaviour, NOT measured on the board.

Design v1.1 §6 is not in the tree at BASE (`plan/design/p8-gate-review/snapshot-design.md` has only §8-§9).
Read from the local ref `origin/akshay-p8-gate:plan/design/p8-gate-review/p8-snapshot-design-v1.1.md:108`.
`plan/10-backend-tasksheet.md` has no B-111 row; the task row is `snapshot-design.md:26`.

## 1. Simply

At the end of a slot we note which driver each named device uses and how many hugepages exist.
After a restore we put that back, check it, and leave a marker only if everything matched.
The danger is not recording; it is replaying under a RUNNING app (restore happens in an active slot,
after deploy), or leaving a device in a state that this use case's cleanup never undoes.

## 2. Facts

### Capture side
- F1. The include point (`playbooks/snapshot_capture.yml:186-190`) runs AFTER the block's `always`
  has written the report (`:178-184`). As placed, a profile cannot reach `daolab_output_file`.
  The include must move into the block, after `fetch_snapshot` (`:162-169`). Still before the apps cleanup.
- F2. The report is a closed five-key contract, in order, in two places: `snapshot_capture.yml:151`
  and `service/snapshots.py:48,180` (`check_report`, anything else = `bad_report`).
  So profile ON + today's controller = every save fails (home kept, quarantine). See Q1.
- F3. The runner passes exactly four snapshot vars (`service/runner.py:832-840`), never
  `daolab_profile_enabled`, so the flag is off everywhere unless an inventory sets it.
- F4. `tests/test_playbooks_snapshot.py:250-254` wants exactly one include of
  `tasks/profile_capture.yml` with the guard text. `_tasks` (`:145-155`) walks blocks, so the move
  in F1 should keep it passing unchanged (to be proven by the run).
- F5. `hdr.json` already has `profile`, always null (`snapshots.py:221-226`); the engine checks the
  header's keys, not the profile's content (`engine.py:543-580`). The replay script must validate it all.
- F6. `usecase` is always a name; `hw_class` may be "" (`runner.py:700`; ml-tvm has none,
  `usecases/ml-tvm.yml:9`). The schema must accept hw_class "".
- F7. `hw_class` in the header/extra vars is the USE CASE's, not a reading of the board (`models.py:458`).

### Inventory
- F8. `inventory/host_vars/dpu-01.yml:23-51`: `bdf` has sdp_pf, cpt_pf, cpt_vfs (a LIST of 24 entries,
  matching its comment) and ml (X-ML added it, correct value). Missing: rpm_pf_a, rpm_pf_b, pem, unsafe_roles,
  unsafe_ids, unsafe_drivers (no hit anywhere in tracked files). Only additions are needed.
- F9. Playbooks read only `bdf.ml` (`verify_clean.yml:84`, `probe.yml:33`, `apps/ml-tvm/deploy.yml:28`);
  nothing iterates `bdf`. `tests/test_ml_tvm.py:123` uses a subset check, so new keys fit.
- F10. The Lab harness inventory has no host_vars (`tests/test_playbooks.py`, `Lab.__init__`):
  my tests pass the roles and unsafe lists themselves, plus one test that parses the real host_vars.

### What each use case's cleanup gives back
| Use case | Device it takes | What cleanup does | 512 MB pages |
|---|---|---|---|
| vpp | rpm_pf_b | `VPP_ansible/playbooks/11_cleanup_04.yml:59-75`: unbind vfio-pci, override rvu_nicpf, bind. Run only if VPP runs or the port is on vfio-pci (`apps/dao-vpp/cleanup.yml:25,37`) | `release_hugepages.yml` |
| smartnic | rpm_pf_a + SDP VFs (not roles) | `smartnic_cleanup/tasks/main.yml:47-53`: devbind to rvu_nicpf / rvu_nicvf, always | `release_hugepages.yml` (`apps/dao-smartnic/cleanup.yml:31-32`) |
| ml-tvm | ml | unbound + saved override, only if the state file exists and saved_driver is '' (`apps/ml-tvm/cleanup.yml:81-87`) | saved count, only if pages were added (`:73-78`) |
| tls-proxy-nginx | none | no rebind (`apps/nginx-tls/cleanup.yml`) | `release_hugepages.yml` only if the resting config copy exists |
| none (DIY) | none | nothing runs on the DPU (`apps/none/cleanup.yml`) | - |

- F11. So a role replayed under a use case that does not own it is NOT given back by that use case's
  cleanup. Example: tls-proxy-nginx + rpm_pf_b recorded on vfio-pci. Replay would take
  away enP2p4s0, where nginx-tls listens (`playbooks/vars/dataplane.yml`, tls-proxy-nginx), and
  cleanup would leave it on vfio-pci for the next user. `verify_clean.yml` has no driver check for the
  RPM PFs. Under another use case, ml is the same kind of problem.
- F12. `release_hugepages.yml:23-28` resets ONE size (512 MB) to the baseline 2, never below: nginx-tls's
  worker dies with one page (`:4-7`). `verify_clean.yml:75-78,123-124` reports only that size, and
  only ABOVE the baseline. A replayed 2 MB count would leak to the next user unseen; a count of 0 or 1
  would break nginx-tls and also go unseen.
- F13. `nginx_tls_crypto.yml:1-6`: the vendor script reserves one 512 MB page per CPU (24, 12 GB here).
  That is the largest count the repo documents for this board.

### Binding
- F14. `/usr/bin/dpdk-devbind.py` (DPDK 21.11) rejects the ML device (`docs/dao-doc-verification.md`,
  E10; `apps/ml-tvm/deploy.yml:7-8`). It cannot serve all roles.
- F15. The runbooks' sysfs way: unbind, write `driver_override`, write `drivers_probe`
  (`09_configure_04.yml:14-22`, `07_restore_02.yml:16-26`). ml-tvm uses override + `drivers/vfio-pci/bind`.
- F16. fakelab's devbind (`tests/fakelab.py:337-348`) only edits a JSON state, never a sysfs tree, so
  it could not prove a sysfs readback anyway.
- F17. [kernel] `driver_override` skips the normal id match: writing `rvu_nicpf` for the ML device
  would let that driver try the wrong hardware. Drivers must be allowed PER ROLE.
- F18. [kernel] Unbinding vfio-pci while a process holds the device can block until it lets go: a hung
  replay under a running app. `apps/ml-tvm/cleanup.yml:42-47` shows how to find holders
  (iommu_group + `<procfs>/*/fd` links to `<vfio>/<group>`).
- F19. [kernel] If the target driver is not registered (`<sysfs>/bus/pci/drivers/<d>` missing), unbinding first
  leaves the device with no driver. Check before unbinding.
- F20. [kernel] Rebinding cpt_pf off rvu_cptpf would remove its VFs, which nginx-tls needs. "VF replay
  disabled" would be broken in effect, although no VF count is written.

### Trust, marker, engine
- F21. The user has root on the DPU during the slot (`p8-akshay-tasks-prep.md` F1), so a
  profile captured there is untrusted text. It must never be templated, be an extra var, or
  choose a sysfs path: the BDF used for writes comes from the inventory and must EQUAL the recorded one.
- F22. `_play(files=...)` (`service/runner.py:719-726,776-780`) already writes JSON to a 0600 file, passes
  only its path and removes it. B-111b can deliver the profile this way with no new mechanism.
- F23. `/run/daolab` in tracked files is only the controller's ticket dir (`config.py:121`). On the DPU
  nothing creates, reads or removes `/run/daolab/profile-applied`. `/run` outlives a booking, so an
  old marker must be removed before replay makes its first change.
- F24. Replay is off: `engine.py:536` `RESTORE_REPLAY_ENABLED = False`. The hook (`:724-725`) sits AFTER the
  job is finished as succeeded (`:721-723`). B-111b must run replay BEFORE that, or a partial replay
  cannot fail the job as restore_incomplete. Interface note only; not touched here.

## 3. Disagreements to settle (rule 13)

- D1. **Q-REPLAY.** Task block: replay every recorded device that isn't unsafe. Q-REPLAY (accepted by Rama,
  `p8-task-breakdown.md:208`) adds: "only roles the use case doesn't own at deploy are skipped", i.e.
  replay ONLY owned roles. The prep note (§3 Q1) offered the opposite as an alternative ("or only devices
  the current use case doesn't own"). F11 supports Q-REPLAY as written. -> Q2.
- D2. "Replay hugepages per size" (task) vs "don't fight release_hugepages / the next deploy" (task):
  cleanup gives back only the 512 MB pool (F12). -> Q3.
- D3. The profile must be in the output (task), but today's controller refuses a sixth key (F2), and its
  parser is outside FILES. Safe only while the flag stays off until B-111b. -> Q1.
- D4. "Each named role that isn't unsafe" includes cpt_pf (F20) and cpt_vfs, which is a list. -> Q4.

## 4. Plan (with the defaults in §6)

1. `dpu-01.yml`: add rpm_pf_a, rpm_pf_b, pem, unsafe_roles, unsafe_ids, unsafe_drivers as given, plus
   `replay_roles` (Q2). Existing lines unchanged.
2. `daolab-profile.py`: Python 3.10 stdlib, `python3 -I`, `--mode capture|replay` required, every
   single-value option once; one JSON line, nothing on stderr, fixed reason codes (as daolab-wipe.py).
   The task's unsafe roles, ids and drivers are also built in: the inventory can add to them, never remove.
   - capture: string roles only, sorted; skip a role that is unsafe by name, live id or live driver, or
     whose device is absent; driver "" = unbound. Read-only. Prints the profile itself, or a refusal + rc 1.
   - replay, all checks before any write: exact keys and types at every level, duplicate JSON keys refused,
     size-capped; usecase equal, else skipped; the "needs hugepages" rule; count limits; then per device:
     role, inventory BDF, recorded id == live id, live id/driver safe, driver allowed for the role,
     target driver registered, no VFIO holder. Unsafe devices are skipped and counted, never touched.
   - replay, then: remove the old marker; hugepages + readback; binds + readback (bounded wait);
     final readback of everything; marker last, by temp file + rename, only if all matched.
     Marker = sha256 of the canonical JSON (sorted keys, no spaces), not of the file's whitespace.
     Any refusal, mismatch or failed write after changes started -> partial, no marker.
   - Bind = unbind, `driver_override`, `drivers_probe` (F14-F16). For "" = unbind, clear the override.
     sriov_numvfs is never written.
3. `tasks/profile_capture.yml`: run the script as root, check the top-level shape, set the profile fact.
4. `snapshot_capture.yml`: move the guarded include into the block after the fetch (F1); add `profile`
   to the report only when enabled and saved. Disabled: the same five keys and values as today.
5. `profile_replay.yml`: resolve; strict checks; copy the profile from the controller path
   `daolab_profile_file` into a 0700 root-only dir on the DPU as 0600 (`copy: src`, no templating, no_log);
   run the script; always delete the copy; write the one-line report. Prefixes: daolab_sysfs,
   daolab_procfs, daolab_vfio_dir, daolab_dpu_root (marker and staging).
   Deploy's sign-off applies: no `allow_destructive_changes` -> replay fails before any write.
6. Tests, red first. The fake sysfs needs a small fake kernel that reacts to unbind/probe by
   moving the `driver` link (regular files alone can't): in-process for tests/dpu, a helper
   thread for playbook runs. No test hook in the script. Besides the task's list:
   BDF differs from the inventory; id differs from live; driver not allowed for the role; target driver missing
   (device not unbound); held VFIO group; failed readback (no marker); old marker removed; numvfs
   never written; hugepage limits; duplicate/nested extra keys; template-looking text stays inert;
   profile capture failure keeps the save; canary (rule 8) on capture and replay.

## 5. Risks

- R1. A live rebind can cut off a running app. Reduced by Q2, the holder check and the per-role
  drivers, not removed: a holder may appear between the check and the unbind, and the holder check only covers vfio,
  not a kernel netdev in use. In normal use deploy has already set the same driver, so replay writes nothing.
- R2. The fake kernel proves our logic, not Marvell's drivers. Real binds are B-114's board run.
- R3. If unbind works and the new bind fails, the device stays changed. Result: partial; no automatic
  rollback (that would be a second risky bind). B-111b must quarantine.
- R4. The rule "vfio-pci needs hugepages, none recorded" rarely fires: nginx-tls's resting pages
  normally make the 512 MB count non-zero. Zero or absent everywhere = none. It does not prove enough FREE pages.
- R5. Nothing removes the marker at cleanup (cleanup.yml is not in FILES). It holds only a hash; replay
  removes a stale one, but until then no reader may trust the marker alone as proof for this booking.
- R6. The profile script path from an included task file must resolve on ansible-core 2.21 and 2.20 (to
  be proven in A/B).

## 6. Questions (each with a default)

- **Q1. Report shape when enabled?** Default: a sixth key `profile`, last, only when enabled AND
  saved; five keys otherwise. Nobody enables the flag before B-111b, which must update `check_report` first.
- **Q2. Which roles may replay?** Default: Q-REPLAY as written, only roles this use case owns:
  `replay_roles: {vpp: [rpm_pf_b], smartnic: [rpm_pf_a], ml-tvm: [ml]}`; others none. Non-owned roles
  are still recorded; replay counts them as skipped, which alone does not make it partial.
  Needs a yes for one new inventory key. **The main decision.**
- **Q3. Which hugepage sizes are written?** Default: record all, write only `daolab_hugepage_kb`
  (512 MB). Another size that differs from live -> not written, partial. Limits for 512 MB: baseline 2
  (`daolab_hugepages_baseline`) to 24 (F13). Outside -> not written, partial; never clamped
  (a clamped count would be an invented one).
- **Q4. cpt_pf and cpt_vfs?** Default: record cpt_pf (driver + VF count), never rebind it; leave out cpt_vfs (a list).
- **Q5. Drivers allowed per role?** Default, built into the script: rpm_pf_a/b: rvu_nicpf or vfio-pci;
  ml: "" or vfio-pci (what its deploy accepts, `apps/ml-tvm/deploy.yml:88-90`). Anything else is
  refused for that device -> partial. Only vfio-pci counts as needing hugepages.
- **Q6. Profile capture fails but the home was saved?** Default: keep the save, report `profile: null`
  plus a fixed message. The home can't be replaced; hdr.json allows null; B-111b skips replay for null.
- **Q7. Statuses?** Default: `applied`, `skipped` (usecase differs), `refused` (nothing written),
  `partial`. An unsafe device in the profile is skipped and counted, the others continue, and the
  result is partial. Hugepages needed but none recorded -> refused, reason `hugepages_missing`.
  The home is already restored by then, so **B-111b must treat both refused and partial (and any
  replay run that fails or gives no report) as restore_incomplete + quarantine** (Rama's rule).
- **Q8. Is the device held by a process?** Default: never kill it; don't rebind -> partial.
- **Q9. Does replay need `allow_destructive_changes`?** Default: yes, as the deploys' rebinds do.

## 7. Interface for B-111b (proposed)
- Capture: pass `daolab_profile_enabled: true`; accept and fully validate `profile`; write it to hdr.json.
- Replay: run `profile_replay.yml` with the profile through `_play(files={"daolab_profile_file": ...})`,
  never as an extra var; run it before the restore job is marked succeeded (F24).
