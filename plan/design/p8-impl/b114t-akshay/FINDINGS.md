# B-114-tools FINDINGS (Stage 0, read-only)

BASE = `999bf965f3a07c93eb66ce2bb4cc1df73c68780b` (`git log --oneline -3`: 999bf96, 9a40bad, c577c91).
file:line references are at BASE. "design" = v1.1 on the evidence branch (local ref, no fetch).

## 1. §10 items mapped to scripts

| Item | Tool |
|---|---|
| §10.1 mock groups (design:161-174) | `mock_suite.sh`, 8 groups as file lists (§2 below) |
| E-15 synthetic 30-user test (E-15 §7.1) | `tests/test_acceptance_capacity.py` (the task lets me pick a test file), run by the `lifecycle` group and by CI |
| §10.2 A->B->A | `aba.py` |
| §10.2 512 MiB timing | `timing.py` |
| §10.2 board readback | `readback.py` |
| §10.2 tripwire plant matrix | `plant_matrix.py` |
| §10.2 human sign-off | `docs/acceptance/p9-signoff.md` |

## 2. Groups
§10.1 has more headings than the task's 8 groups. Where the extra ones go:
- F-5-1 and "Ticket/secret rules" -> `ticket`
- P-0, row 25, the pins, floors and tool tests -> `platform`
- Rotation (B-106b) is not on rama: no test exists. mock_suite.sh says so.

| Group | Files |
|---|---|
| challenge | test_challenges, test_api_challenges |
| ticket | test_tickets, test_hostcheck, test_api_startup, test_runner_secret, test_secret_env_rule, test_secret_env_scrub |
| save | dpu/test_capture, dpu/test_wipe, test_snapshots, test_runner_snapshot, test_engine_snapshot, test_playbooks_snapshot |
| restore | dpu/test_restore, test_dputransport, test_engine_restore, test_playbooks_restore, dpu/test_profile, test_playbooks_profile, test_engine_replay, test_profile_e2e |
| tripwire | dpu/test_tripwire, test_tripwire, test_engine_tripwire, test_playbooks_tripwire, test_playbooks_cleanup_residue, test_force_clean |
| lifecycle | test_agecli, test_keys, test_api_keys, test_cli_keys, test_approvals, test_migration_14, test_migrations_guard, test_acceptance_capacity |
| dashboard | test_dashboard_lint, test_dashboard_xss |
| platform | test_platform_floor, test_age_install, test_age_pin, test_pubkey_strict, test_catalog_template_guard, test_orphans_canary, test_vm_ids, test_vm_names_review, test_vm_names_strict, test_runner_path_fakes, test_ml_tvm, test_docs_references, test_acceptance_tools |

"A new p8 test file" needs a definition. A docstring tag can be forgotten, so the test holds a closed list of the
36 test files that existed at `40ebd6d` (the gate base). **Every other test file must be in a group.**
test_force_clean is in that list and also in `tripwire`, because B-109bc added the skip_verify refusals there.
Cost: X-WIRE, B-108a and other open work that adds a test file must also add one line to mock_suite.sh, or CI
fails once both are merged.

## 3. How aba.py reaches the DPU as lab
- The booking body takes `ssh_pubkey` (api.py:153). aba.py sends the `.pub` next to the given private key.
- GET /reservations/{id} returns `access` {login, host, auth, live, ...} (api.py:243-260). It must say login
  `lab` and auth `ssh-key`. aba.py never asks for a password and never reads that field.
- ssh uses `-F /dev/null`, BatchMode, strict host key checking against a given known_hosts file,
  IdentitiesOnly and `-i <key>`. The remote command is `/usr/bin/python3 -I -B -`. A small stdlib script
  (3.10) arrives on stdin and answers with one JSON line of counts or a hash.
- lab's keys come from the backend at login (sshd-daolab.conf), not from /home/lab/.ssh. So a fresh home can
  equal skel.

## 4. Not possible before B-108a / B-108b
At BASE `service/api.py` has no `/snapshots`, `/admin/setups/{name}/snapshots` or `/reservations/{id}/restore`.

| Call (contract: p8-task-breakdown.md §8) | Needs | Used for |
|---|---|---|
| POST /admin/setups/{name}/snapshots {enabled} | B-108a | on before the run, off after it (only with an admin token file) |
| booking rule: save_snapshot = 1 on an enabled setup | B-108a | without it, nothing is saved (`save_off`) |
| GET /snapshots | B-108a | which snapshot A's slot made |
| GET /snapshots/{public_id}/key.age | B-108a | A unwraps S; B must be refused |
| POST /reservations/{id}/restore {public_id, s_b64} | B-108b | A's restore |
| per-user and global quotas | B-108a | the 30-user test's quota part (skipped, with that reason) |

So **no full A->B->A can run at BASE**. aba.py checks these routes first, before it books anything. An empty body
on the restore route has no side effect, because a real route must refuse it at validation. FastAPI's missing
route is a 404 with `{"detail": "Not Found"}`; the API's own 404 has `error.code`. Only the first gives
"needs B-108a/B-108b", so once the tasks land a wrong id is not reported as a missing feature.

## 5. Facts that shaped the plan
- **S.** For the restore, aba.py unwraps S with `service.agecli.decrypt_file` (identity on age's stdin; the only
  age wrapper, §5.2) and POSTs it. So rule 8's canary applies. It refuses plain http unless the API is on
  loopback, and it ignores proxies and refuses redirects.
- **Restore must come before any login.** It refuses unless the home equals skel (daolab-restore.py step 7).
  On Ubuntu, pam_motd may create `~/.cache/motd.legal-displayed` at login. **Not checked on this board.**
  So in A's second slot, aba.py makes no ssh connection before the restore. B's check reports exactly that
  one empty file as `login_files`; everything else counts in `differ`. If the file does appear, a real user who
  logs in before restoring will be refused. That would be a product question for Rama.
- **Legacy home (E-13).** The first save on an enabled setup would put the current home into A's snapshot and
  wipe it. aba.py stops before writing anything if A's first home has any difference from skel.
- **The cap is on the raw tar** (E-8). A tree of 512 MiB of data is over it (headers), so timing.py makes
  511 files of 1 MiB: the largest round tree that fits. It reports the script's own raw_bytes.
- **Production fetches with become through slurp** (snapshot_capture.yml:37-38, base64 in memory), not scp. An scp
  time would be too good. timing.py's fetch step runs `ansible -b -m ansible.builtin.fetch`, the same path.
- **The tripwire check must go through production's own transport.** The connection's processes are in the
  `proc` class. plant_matrix.py uses `service.dputransport` and `service.tripwire`, with the checker that the last
  cleanup staged. The first check must be `tripwire:ok`, or nothing is planted.
- **Where the tools run:** aba.py, plant_matrix.py, `timing.py fetch` and `readback.py compare` run on the
  controller; `timing.py capture`/`finish` (as dao-test) and `readback.py collect` run on the board (3.10 stdlib).
- **Only new files.** No service code, playbook or existing test changes, so behaviour with snapshots off is
  unchanged. The full suite shows it.

## 6. Plants
Every plant is a new entry the tool makes itself (O_EXCL, random id) and cannot take effect. Un-plant removes it
only if it is still exactly what was planted. Expected finding: exactly `tripwire:<class>:1`.

| Class | Plant (`ID` = `daolab-plant-<16 hex>`) | Why it has no effect | Real board |
|---|---|---|---|
| identity | `/etc/profile.d/ID.txt` | login shells read only `*.sh` | yes |
| sudo | `/etc/sudoers.d/ID.disabled`, comment only, 0440 | sudo skips names with a dot | yes |
| ssh | `/etc/ssh/ID` | not under sshd_config.d | yes |
| sched | `/etc/cron.d/ID.disabled` | cron skips names with a dot | yes |
| bin | `/usr/local/bin/ID`, 0644 | not executable | yes |
| mount | a 4 KiB read-only tmpfs on `/var/lib/daolab/ID` | empty; no class looks there | yes |
| proc | a copy of `sleep` in `/var/lib/daolab/ID`, exits by itself after 6 h | only sleeps | yes |
| tmp | `/var/tmp/ID` | a small text file | yes |
| daolab | `/etc/daolab/ID` | nothing reads it | yes |
| boot | `/etc/systemd/system/ID.service` | - | **mock only** |
| kmod | `/etc/modprobe.d/ID.conf` | - | **mock only** |

boot and kmod are refused both on the controller and by the board-side code when the root is `/`.
§10.2 also wants a quarantine that only a clean re-run clears. `hold` plants and leaves the plants, the operator
ends the slot, and `recover` removes them before force-clean. The log makes that safe after a crash too.

## 7. Risks
- The tools drive a shared board. They need --board-booked-for-testing, and I only run them on fakes.
- If the network drops during a plant, the plant's state is unknown. Its log line is already on disk, so
  `recover` removes it. A log with open entries blocks any new plant.
- A process started by the proc plant outlives its ssh session on purpose; it ends by itself after 6 h.

## 8. Questions (each has a safe default, so I continue)
- Q1: capacity test as a script or a test? **Default:** `tests/test_acceptance_capacity.py`, so CI runs it.
- Q2: what is a Phase 8 test file? **Default:** every test file not in the closed 36-file list (§2).
- Q3: should aba.py switch the snapshot flag? **Default:** only with `--admin-token-file`: on before, off
  after, always. Sign-off comes before any real enablement. Without the option it never touches the flag.
- Q4: may the API be plain http? **Default:** only on loopback, because S is sent to it.
- Q5: plants per class? **Default:** §6, for Rama's review before the board run.
- Q6: which timing counts as the fetch? **Default:** Ansible's fetch with become, as production does.
