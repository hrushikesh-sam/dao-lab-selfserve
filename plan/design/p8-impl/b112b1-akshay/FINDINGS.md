# B-112b-1: Stage 0 findings (read-only)

- Written: 2026-11-29T15:57:38Z
- BASE: `fc8b5baf6066287a6ba4e23610bb4b61d3fb82fc`. That is `origin/rama` after one `git fetch origin`: "Merge pull request #22 from hrushikesh-sam/b109bc".
- Worktree: `~/b112b1`, branch `b112b1`, HEAD = BASE, clean (`git status --short | wc -l` gave 0 before and after Stage 0).
- Stage 0 only read files and ran `git fetch` / `git log` / `git rev-parse`. No test or playbook was run, and no repo file was changed.

## 0. In short

After a booking, cleanup leaves five things behind that the tripwire would report:
- the otel agent's config, which still names the last reservation and user;
- the app exporter's systemd unit;
- two SmartNIC files in `/tmp`;
- the ml-tvm smoke-test binary.

None of these comes from bringup. All of them come from deploy, except `/tmp/pci-after.txt`, which the SmartNIC **cleanup** runbook writes itself.

The fix only touches playbooks:
- cleanup rewrites the otel config to one fixed file;
- cleanup removes the exporter unit, its enable link, the two `/tmp` files and the smoke binary.

Each removal is safe when the item is not there. The harness can prove all of it, including a real `daolab-tripwire.py collect --root` over a fake board. To do that it needs one small opt-in extension of `tests/fakelab.py`'s `systemctl` (§4).

Things to know before Stage 1:
1. `/tmp/pci-after.txt` is created by cleanup, not deploy. The task text says "SmartNIC deploy".
2. Both `/tmp` paths are hard-coded in `dao-smartnic/**`, which is outside the allowed files, so the removal goes in the wrapper `playbooks/apps/dao-smartnic/cleanup.yml`.
3. `deploy/tripwire/README.md` §"Noise rules" (lines 106-116) will describe the old cleanup. I may not edit `deploy/**`, so this needs a follow-up (Q9).
4. "Before the booking" can only mean the board's **steady state**, after at least one earlier booking and cleanup. On a board that has never been booked, `otelcol.yaml` is absent, and after the first cleanup it is the fixed file. That is by design (Q1, R1).

## 1. Items: where they come from, what cleans them today, what the tripwire sees

All `file:line` references are at BASE.

| Item | Created by | Use cases | Cleaned today? | Bringup touches it? | Tripwire class / fingerprint record |
|---|---|---|---|---|---|
| `/etc/daolab/otelcol.yaml` | `playbooks/roles/otel_agent/tasks/main.yml:15-20` (template `otelcol.yaml.j2`, mode 0644; dir `:9-13`); path default `roles/otel_agent/defaults/main.yml:23`. The identity comes from `playbooks/deploy.yml:61-72`: attributes `daolab.reservation`, `daolab.user`, `daolab.role`, `daolab.setup`, `host` (`:65-70`), rendered at `otelcol.yaml.j2:48-55`; the collector address is at `:63-67`. The role is a no-op without a collector (`tasks/main.yml:2-4`); the runner passes `daolab_otel_collector` = `otel_agent_endpoint` (`service/runner.py:612`). | every use case with an `on: dpu` role, when a collector is configured: vpp, smartnic, tls-proxy-nginx, ml-tvm (`usecases/*.yml`). Not diy (`daolab_dpu_role` is `''`, `tasks/plan_vms.yml:38`). | **No.** `cleanup.yml:28-31` only runs `systemctl disable --now daolab-otel`. The file keeps the last reservation's id and user. `reconcile.yml` does not touch otel at all. | No. `bringup.yml:52-55` only creates `etc/daolab` and `hw_class`. | `daolab`: `collect_daolab` (`playbooks/files/daolab-tripwire.py:439-440`) = `tree("etc/daolab")` with full records (`entry_record`, `:214-231`). The record is `["daolab","file",rel,mode,uid,sha256(content)]`, so bytes, mode and owner uid all count. |
| `daolab-app-exporter.service` (unit dir default `/etc/systemd/system`) | `playbooks/tasks/app_exporter.yml:11-25`. The file has an app-specific `ExecStart` (`:21`). `:29-35` runs `daemon-reload`, `restart` if the file changed, and `enable --now`. Included by `apps/dao-vpp/deploy.yml:127-130`, `apps/nginx-tls/deploy.yml:55-58`, `apps/dao-smartnic/deploy.yml:60-63` and `apps/ml-tvm/deploy.yml:204-207`. | vpp, smartnic, tls-proxy-nginx, ml-tvm (`none` has no exporter) | **Partly.** `disable --now` runs at `apps/dao-vpp/cleanup.yml:27-30`, `apps/nginx-tls/cleanup.yml:8-10`, `apps/dao-smartnic/cleanup.yml:12-15` and `apps/ml-tvm/cleanup.yml:29-32`; `reconcile.yml:55-62` stops active `daolab-app-*`. The **unit file stays**, with the last app's arguments. On real systemd, `disable` removes the `multi-user.target.wants` link. | **No**, so the pre-booking state is **absent** (not installed, not enabled, not active). | `boot`: `collect_boot` (`:327-331`) is files only, never `systemctl`. It records `tree("etc/systemd/system")` minus timers: `["boot","file",rel,sha256]`, `["boot","link",rel,target]` for `*.wants/*` links, and `["boot","dir",rel]`. The count is 2 whenever the last app differs from the baseline's. |
| `/tmp/dao-smart-nic-ansible.log` | `dao-smartnic/dao_smart_nic_ansible_direct/roles/smartnic_launch/tasks/main.yml:55-74` (redirect at `:69`; read at `:89`, `:98`), via `playbooks/02_launch_verify.yml`. It is imported **unchanged** by `playbooks/apps/dao-smartnic/deploy.yml:48-50`, only when dao-smart-nic is not already running. Written as root (`02_launch_verify.yml:5`, `become: true`). | smartnic | **No.** | No | `tmp`: `collect_tmp` (`:424-436`) records `["tmp","file",rel,uid,size]` (never the content). |
| `/tmp/pci-after.txt` | **The cleanup, not the deploy:** `.../roles/smartnic_cleanup/tasks/main.yml:55-62` (write at `:57`; read by the diff at `:69-77`), via `playbooks/03_cleanup.yml`, imported unchanged by `playbooks/apps/dao-smartnic/cleanup.yml:17-18`. Root (`03_cleanup.yml:5`). | smartnic (also every reconcile of a smartnic reservation: `reconcile.yml:48-49` imports the app cleanup) | **No.** It is rewritten by every SmartNIC cleanup; its size follows `dpdk-devbind.py -s` output. | No | `tmp`, as above. |
| `/usr/local/bin/daolab-ml-smoke` | `playbooks/apps/ml-tvm/deploy.yml:169-174` (copy, mode 0755; path `ml_smoke_bin`, default at `:166`) | ml-tvm | **No.** `apps/ml-tvm/cleanup.yml:84-88` removes only `state.json`. | No | `bin`: `collect_bin` (`:338-350`) records the `usr/local/bin` tree with full records: `["bin","file",rel,mode,uid,sha256]`. |

Related items that are **not** in scope. They are listed so Rama can see why they are not reported in steady state:
- `daolab-otel.service` (`roles/otel_agent/tasks/main.yml:22-28`): its bytes are constant (bin path + config path). Deploy enables it and cleanup disables it, so it is stable after the first booking.
- `/usr/local/bin/daolab-app-exporter` (`tasks/app_exporter.yml:4-9`) and `/usr/local/bin/otelcol-contrib` (`roles/otel_agent/tasks/binary.yml`): their bytes are constant per repo release, so they are stable after the first booking. A release that changes them needs a re-baseline. This is B-112a §7, and the README says the same.
- `/etc/default/daolab-ml` (`apps/ml-tvm/deploy.yml:178-195`) and `<ml_state_dir>/last-smoke.log`: no tripwire class walks `etc/default` or `var/lib`, so the tripwire does not see them (Q10).
- `etc/daolab/authorized_keys/lab` (daolab class): revoke empties it (`roles/dpu_access/tasks/revoke.yml:19-24`), so it is stable after the first booking.
- nginx-tls config and `/var/www/html`: out of scope, as the task says.

## 2. The harness and its path prefixes

- **`Lab`** (`tests/test_playbooks.py:74-145`) runs the real `ansible-playbook`:
  - local connection, with `tests/fakelab.py` installed under the command names;
  - `Lab.run` always passes `daolab_sysfs` and `daolab_hugetlbfs` (`:115-118`);
  - it sets `FAKELAB_UNIT_DIR = lab.dir` (`:128`) and `ANSIBLE_LOCAL_TEMP = lab.dir/tmp` (`:129`). So the fake board root **must not be `tmp_path` itself**, or ansible's temp files would show up in the `tmp` class. It will be `tmp_path/"board"`.
- **`books`** (`:538-577`) supplies stand-ins for the VPP and SmartNIC runbook playbooks. They only echo, plus `fakeproc`. Its prefixes are `app_exporter_bin`, `app_exporter_unit_dir`, `restore_before`, `smartnic_binary`, `dpu_access_root` and `ansible_become: False`.
  - The real SmartNIC roles therefore **never run in tests**, so nothing writes the laptop's real `/tmp`.
  - The new test uses its own stand-ins, which write the two files under `<board>/tmp`, the way the real roles do under `/tmp`.
- **otel prefixes:** `otel_agent_bin`, `otel_agent_config`, `otel_agent_unit_dir`, `otel_agent_home` (`:363-371`).
  - `tasks/binary.yml` downloads only when `otel_agent_bin` is missing, so the test seeds a fake binary and never downloads.
- **ml-tvm:** `MlBoard` (`tests/test_ml_tvm.py:268-391`) provides prefixes for everything ml-tvm touches, including `ml_smoke_bin`, `ml_env_file`, `ml_state_dir` and `ansible_remote_tmp`.
  - Guard tests: `test_no_ml_host_path_is_a_literal_outside_a_default` and `test_the_ml_host_path_defaults_are_todays_values` (`:200-215`) require every host path in `apps/ml-tvm/cleanup.yml` to appear only inside `| default('<today's value>')`.
  - `test_no_secret_reaches_the_ml_tvm_files` (`:115-119`) bans the words secret/token/password in that file. The fix follows both.
- **`daolab_dpu_root`** (default `''`, "for tests only"): used at `snapshot_capture.yml:46`, `home_wipe.yml:37` and `verify_clean.yml:131`. It is not passed by `service/` (grep: no hits).
- **No prefix exists for `/tmp`.** The proposal is to reuse `daolab_dpu_root` (Q4).
- **fakelab `systemctl`** (`tests/fakelab.py:234-280`) tracks only `active`/`inactive`. It has no notion of enabled, creates no `.wants` links, `daemon-reload` is a no-op, and units are never forgotten. A unit missing from the state can start only if its file is in `$FAKELAB_UNIT_DIR`.
  - So without a change, (1) a deploy whose unit dirs are inside the fake root fails with "Unit not found", and (2) "enabled" can't be shown. See §4.
- **Can the checker run over the fake root? Yes**, for all four classes involved (`boot`, `bin`, `tmp`, `daolab`): they are pure filesystem walks.
  - The test will run `python3 -I playbooks/files/daolab-tripwire.py --mode collect --root <board> --proc <empty dir>` with `{"format":"daolab-tripwire-collect/1","ignore":{}}` on stdin, using **no ignore globs**.
  - It compares only those four classes. The others read the fake `--proc`/identity files, and nothing in this task touches them.

## 3. Proposed fix

Nothing in deploy changes. The new tasks have **no `step:` names**, so the cleanup job steps stay as they are today (Q8). Every new task is safe when its item is absent.

1. **otelcol.yaml goes back to a fixed file.**
   - New `playbooks/roles/otel_agent/files/otelcol-rest.yaml`: static bytes, not a Jinja template, so it is identical every time.
   - New `playbooks/roles/otel_agent/tasks/rest.yml`, run from `cleanup.yml` play 1 right after the existing `disable --now daolab-otel` (`include_role: otel_agent, tasks_from: rest`, become). Including the role loads its defaults, so the path is the same `otel_agent_config` that deploy writes. It does three things:
     - `stat` with `follow: false`. If nothing is there, it does nothing: no file and no directory is created. A board or use case that never ran the agent stays as it was.
     - If the path is anything but a regular file (a planted symlink, a dir), it is removed first (`file: state=absent` removes a link, not its target).
     - It copies the fixed file with `mode: "0644"`, `owner: "{{ otel_agent_rest_owner }}"` and `group: "{{ otel_agent_rest_group }}"`. These are new role defaults, both `root` (Q3). The test overrides them with the test user.
2. **The exporter unit is removed.**
   - New `playbooks/tasks/app_exporter_remove.yml`. It is included right after the existing "stop the health exporter" / `disable --now` task in each of the four app cleanups. The existing task stays as it is.
   - It removes `<unit_dir>/multi-user.target.wants/daolab-app-exporter.service`. That link is what `enable` makes from the unit's `WantedBy=multi-user.target`; the explicit removal covers a `disable` that failed silently because of the `|| true`.
   - It removes `<unit_dir>/daolab-app-exporter.service`.
   - When either was removed, it runs `systemctl daemon-reload` and `systemctl reset-failed daolab-app-exporter 2>/dev/null || true`.
   - `<unit_dir>` is `app_exporter_unit_dir | default('/etc/systemd/system')`, the same expression as `tasks/app_exporter.yml:14`.
   - `reconcile.yml:48-49` imports the app cleanup, so reconcile removes the unit too.
3. **SmartNIC /tmp files.**
   - In the last play of `apps/dao-smartnic/cleanup.yml`, after the existing `step: stop_app` (the process is gone) and the hugepage release, remove `{{ daolab_dpu_root | default('') }}/tmp/dao-smart-nic-ansible.log` and `.../tmp/pci-after.txt` (become).
   - It runs after the runbook's own diff, which reads `pci-after.txt`. If the runbook cleanup fails (no `allow_cleanup`, or the process won't stop), this play never runs, so the launch log is kept for diagnosis.
4. **ml-smoke.** At the end of `apps/ml-tvm/cleanup.yml`, remove `{{ ml_smoke_bin | default('/usr/local/bin/daolab-ml-smoke') }}` (become). The default literal is today's value, which the ml guard tests need.

### The fixed otelcol template (proposed text, exact bytes, LF, trailing newline)

```yaml
# daolab-otel resting config, written by cleanup (B-112b-1). No reservation holds this board:
# daolab-otel is stopped and disabled, and this file names no reservation, user, setup, host or
# collector. The next deploy rewrites it.
receivers:
  nop:
exporters:
  nop:
service:
  telemetry:
    metrics:
      level: none
  pipelines:
    metrics:
      receivers: [nop]
      exporters: [nop]
```

It has no `daolab.*` attributes, no `host`, no collector endpoint and no Jinja delimiters. It is a no-op pipeline, so an accidental `systemctl start daolab-otel` runs an agent that listens nowhere and sends nothing, instead of crash-looping every 5 s (`Restart=on-failure`, `RestartSec=5`).

**UNVERIFIED:** I have not checked that otelcol-contrib 0.160.0 accepts this file (`nop` receiver/exporter, `metrics.level: none`). No such binary is run here. Q2 has a comment-only alternative.

## 4. Tests (Stage 1: red first)

New file `tests/test_playbooks_cleanup_residue.py`:
- It reuses `Lab`, `lab`, `api` and `board` from `tests/test_playbooks.py` (imported, not edited) and `MlBoard`/`ml` from `tests/test_ml_tvm.py`.
- It has its own SmartNIC stand-in books:
  - `02_launch_verify` writes `<board>/tmp/dao-smart-nic-ansible.log` and starts the fake process;
  - `03_cleanup` writes `<board>/tmp/pci-after.txt` and stops it.
- Every run passes `ansible_become: False` and `ansible_remote_tmp` under `tmp_path`, so nothing uses sudo and nothing touches the laptop's `/etc`, `/tmp`, `/usr` or `/var`.

The fake board `tmp_path/board` is seeded with what a board has before a booking:
- `etc/daolab/hw_class` (dir 0755);
- `etc/systemd/system/` with an unrelated `nginx-tls.service` and `multi-user.target.wants/nginx-tls.service`;
- `usr/local/bin/otelcol-contrib` (fake, so no download);
- `usr/local/bin/daolab-app-exporter` (a copy of `playbooks/files/daolab-app-exporter`, 0755: what an earlier booking left);
- an empty `tmp/`.

All the prefixes point into it: `otel_agent_config`, `otel_agent_unit_dir`, `otel_agent_bin`, `app_exporter_unit_dir`, `app_exporter_bin`, `ml_smoke_bin`, `daolab_dpu_root`.

Planned tests:
1. **smartnic round trip.**
   - Two bookings: deploy.yml and then cleanup.yml for reservation 12 / alice, then for 13 / bob, with a collector set.
   - During the booking: the exporter unit and both `/tmp` files exist, and `otelcol.yaml` names the user. This shows the test exercises the real tasks.
   - After each cleanup:
     - (a) exporter unit file and wants link are absent, and the unit is gone from fakelab's state (as before the booking);
     - both `/tmp` files are absent;
     - `otelcol.yaml` equals `otelcol-rest.yaml` byte for byte, mode 0644, owner the test uid.
   - (b) The two cleanups leave byte-identical `otelcol.yaml` with neither user name in it.
   - (c) Checker `collect`: the `boot`, `bin` and `tmp` fingerprints are equal before booking 12 and after each cleanup. `daolab` is equal after cleanup 12, after cleanup 13 and after a repeat cleanup. It is not compared with the never-booked board: absent → fixed file is by design (R1).
2. **ml-tvm round trip** (MlBoard): deploy then cleanup.
   - The smoke binary and the exporter unit are absent afterwards.
   - The `bin` and `boot` fingerprints equal the pre-booking ones.
   - It also has a different `ExecStart` from smartnic, so leftover unit bytes would show.
3. **vpp and tls-proxy-nginx:** app deploy then app cleanup (existing helpers' vars) leave no exporter unit file or wants link. These two also create the unit.
4. **Idempotent:** a second `cleanup.yml` (and a second app cleanup) right after the first gives rc 0 and identical fingerprints and bytes.
5. **Absent is harmless (rule 7):**
   - `cleanup.yml` with `daolab_app=none` on a board with no `otelcol.yaml` gives rc 0, and `otelcol.yaml` is still absent (not created);
   - each app cleanup on a board without the unit, the `/tmp` files or the smoke binary gives rc 0.
6. **Symlink planted at the `otelcol.yaml` path → a file outside the board:** after cleanup the path is a regular file with the fixed bytes, and the link's target is unchanged.
7. **Static:** `otelcol-rest.yaml` holds no `daolab.`, `host`, `endpoint`, `{{`, `{%` or `{#`, and parses as YAML.

**fakelab change** (`tests/fakelab.py`). The extension is opt-in, so existing tests see exactly today's behaviour. When `FAKELAB_SYSTEMD_DIR` is set (the test sets it with `monkeypatch.setenv`; `Lab.run` copies `os.environ`):
- a unit's file is looked up there instead of in `$FAKELAB_UNIT_DIR`;
- `enable` creates `multi-user.target.wants/<unit>` → `../<unit>`, and `disable` removes it;
- `daemon-reload` forgets a unit that fakelab loaded from a file when that file is gone and the unit is not active;
- `reset-failed` is accepted (a no-op).

Without this, a deploy whose unit dirs are inside the fake root fails with fakelab's "Unit not found", and enabled state can't be shown. Q6 has the fallback.

Unchanged and expected to pass: `tests/test_playbooks.py`, `tests/test_cleanup_flow.py` (engine level, MockRunner), `tests/test_ml_tvm.py`, `tests/test_tripwire.py`, `tests/dpu/test_tripwire.py`.
- I checked for change-sensitive assertions: the `changed=0` checks are deploy-only (`test_playbooks.py:710`, `:1130`), and no test asserts that the exporter unit survives a cleanup.
- The synthetic ignore lists (`deploy/tripwire/synthetic-test.json`, `tests/test_tripwire.py:27-32`) stay as they are.

## 5. FILES (final, after review on 29 Nov: 11 files)

The review overrode the §3.1 and §8 defaults:
- **Q1:** cleanup now **deletes** `otelcol.yaml` instead of rewriting it, so there is no fixed file and no owner/group defaults.
- **Q7:** reconcile deletes it too.
- **Q9:** the README is updated in this task.

The condition for Q1 was checked first: nothing starts or enables otel between bookings.
- It is enabled only by deploy (`roles/otel_agent/tasks/main.yml:35-38`).
- The handler (`roles/otel_agent/handlers/main.yml:1-3`) is notified only by deploy tasks.
- The unit starts at boot only while enabled (`templates/daolab-otel.service.j2:12-13`), and cleanup disables it (`cleanup.yml:32`).
- `roles/host_vm/templates/user-data.j2:33` runs inside the VMs only.
- There is nothing in `bringup.yml`, no timer or cron in `playbooks/` or `inventory/`, and no mention in `service/`.

| File | Change |
|---|---|
| `playbooks/roles/otel_agent/tasks/remove.yml` | new: `otel_agent_config` removed (`state: absent`, never through a link), shared by cleanup and reconcile |
| `playbooks/cleanup.yml` | play 1: include `otel_agent` `tasks_from: remove` after the existing otel disable |
| `playbooks/reconcile.yml` | DPU play: include `otel_agent` `tasks_from: remove` |
| `playbooks/tasks/app_exporter_remove.yml` | new: wants link + unit file removed, daemon-reload / reset-failed when removed |
| `playbooks/apps/dao-vpp/cleanup.yml` | include it after "stop the health exporter" |
| `playbooks/apps/nginx-tls/cleanup.yml` | include it after `step: stop_app` |
| `playbooks/apps/dao-smartnic/cleanup.yml` | include it after "stop the health exporter"; last play removes the two `/tmp` files after the runbook's diff and the stop check |
| `playbooks/apps/ml-tvm/cleanup.yml` | include it after "stop the health exporter"; remove `ml_smoke_bin` at the end |
| `deploy/tripwire/README.md` | lines 106-116 only: the new cleanup behaviour |
| `tests/test_playbooks_cleanup_residue.py` | new (§4; otelcol checks are now "absent", plus a reconcile-path test) |
| `tests/fakelab.py` | opt-in `FAKELAB_SYSTEMD_DIR` systemd files + `reset-failed` (§4) |

**12th file (approved 29 Nov): `tests/test_playbooks.py`, `Lab.run`'s default extra vars only.** It adds `daolab_dpu_root` (= `<lab dir>/dpu-root`) and `otel_agent_config` (= `<lab dir>/etc/otelcol.yaml`) next to `daolab_sysfs`. Explicit values still win.

The reason: many existing tests run `cleanup.yml`, `reconcile.yml` or the SmartNIC app cleanup without these overrides:
- the reconcile runs in `test_playbooks.py` and `test_vm_names_review.py`;
- `cleanup()`;
- the four SmartNIC cleanup tests.

With the new cleanup tasks and no harness default, those tests would have acted on the laptop's real `/etc/daolab/otelcol.yaml` and `/tmp/{dao-smart-nic-ansible.log,pci-after.txt}`. The condition: with only this change, `test_playbooks.py`, `test_vm_names_review.py` and `test_cleanup_flow.py` must give the same per-test results as the baseline.

Not changed in this task: the `|| true` on `cleanup.yml:32`. It is a follow-up: a unit left enabled shows up as `tripwire:boot`.

These are not touched: `service/**`, `engine.py`, `runner.py`, `models.py`, `config.py`, `deploy/**`, `dashboard/**`, `playbooks/files/daolab-tripwire.py`, `dao-smartnic/**`, `VPP_ansible/**`, `bringup.yml`, `deploy.yml`, `reconcile.yml`, `verify_clean.yml`, `tasks/app_exporter.yml`, and every existing test file.

## 6. Risks

- **R1. Baseline timing.** On a never-booked board:
  - `otelcol.yaml` is absent, and after the first cleanup it is the fixed file (daolab +1);
  - `daolab-otel.service`, the exporter and otelcol-contrib binaries, `lab`'s sudoers drop-in and so on also first appear at the first booking.
  
  The live board also still carries pre-B-112b-1 leftovers: the last reservation's `otelcol.yaml`, the exporter unit, possibly both `/tmp` files (the clean-reinstall notes list `/tmp/pci-after.txt` as left behind), and `daolab-ml-smoke`. The first B-112b-1 cleanup changes all of them. **So a strict production baseline must be taken after one booking and cleanup on B-112b-1 code.** That is Rama's procedure, and nothing here takes one.
- **R2. A board where bringup never ran.**
  - `etc/daolab` may not exist. `rest.yml` writes only where a config already exists, so it creates nothing.
  - The four removals are `state: absent`, which is fine when the item is absent.
- **R3. The user was root.**
  - They could plant a symlink at `otelcol.yaml`, at the unit path or at the `/tmp` names. `rest.yml` never writes through a link (§3.1), and `file: state=absent` removes the link itself.
  - Pre-existing and outside the allowed files: the runbook's root `> /tmp/pci-after.txt` (`smartnic_cleanup/tasks/main.yml:57`) and `> /tmp/dao-smart-nic-ansible.log` follow a planted link. `fs.protected_symlinks` would block that in sticky `/tmp`; it is **not checked on the board**.
- **R4. Partial cleanup.** If revoke or the otel disable fails, play 1 stops on that host and the config keeps its identity. `reconcile.yml` never runs `cleanup.yml` play 1, so a later reconcile does not fix it. The tripwire would then report `daolab`, and the setup is quarantined. That is detection working, but noisy (Q7).
- **R5. A failed exporter unit** stays listed by systemd after its file is gone, until `reset-failed`. This is handled best-effort.
- **R6. Losing the SmartNIC launch log** for diagnosis. It is removed only after a successful runbook cleanup; the deploy job's output already shows its last 100 lines (`smartnic_launch/tasks/main.yml:96-104`).
- **R7. The `bin` class** stays sensitive to repo releases that change `daolab-app-exporter` or otelcol-contrib (unchanged by this task; B-112a §7).
- **R8. What the harness can't prove.** It can't prove real systemd behaviour: that `disable` removes the link, that `daemon-reload` forgets a removed unit, or `reset-failed`. The real SmartNIC roles' writes are taken from reading the code (`file:line` above), not from running it. Ownership in tests is the test user, never root. Board proof is B-114/Phase 9, not this task.
- **R9. The docs go stale.** `deploy/tripwire/README.md:106-116` and the comment at `tests/test_tripwire.py:25-26` describe the old cleanup. The synthetic baseline's ignore globs for these items become unnecessary, but stay harmless.

## 7. Contradictions found (rule 12)

1. **Base.** The global instructions say the patch stack is "on rama (40ebd6d)". This task says BASE = latest `origin/rama`, which is `fc8b5ba`. I used `fc8b5ba`; the old stack was merged long ago (PR #7). Default: keep `fc8b5ba`.
2. **Task text vs code:** "`/tmp/pci-after.txt` (SmartNIC deploy)". It is written by the SmartNIC **cleanup** runbook (`smartnic_cleanup/tasks/main.yml:57`). This doesn't change the fix (remove it at the end of the cleanup) but matters for "deploy then cleanup" reasoning.
3. **README vs new behaviour.** `deploy/tripwire/README.md:111-116` says "cleanup only disables it", "cleanup leaves it", and that `daolab-ml-smoke` is "not removed by its cleanup ... stable after the first ml-tvm deploy". After B-112b-1 these are false, and `deploy/**` is off-limits here (Q9).

## 8. Questions (each with the default I'll use if you just say "go")

1. **otelcol.yaml: fixed file or delete?** Deleting would also be byte-identical every time and would match a never-booked board (no R1 for this item). Default: **the fixed file, as decided with Rama**, written only where a config exists.
2. **The fixed file's content.** Default: **the no-op pipeline in §3**. Alternative: comments only, which makes an accidental start fail and crash-loop. Either way it is UNVERIFIED against otelcol-contrib 0.160.0. Akshay could check it on the board with `otelcol-contrib validate --config <file>`, but only with your go: that is the live DPU.
3. **Owner/group root:root** via new role defaults `otel_agent_rest_owner` and `otel_agent_rest_group`, so a chown made during the booking is undone too. Default: **yes**.
4. **Prefix for `/tmp`.** Default: **reuse `daolab_dpu_root`** (existing, tests only, default `''`). Alternative: a new `smartnic_tmp_dir` (default `/tmp`).
5. **Exporter:** also remove the wants link explicitly and `reset-failed`? Default: **yes**.
6. **fakelab:** opt-in `FAKELAB_SYSTEMD_DIR` extension? Default: **yes**. Fallback: keep the unit dirs at `lab.dir` (outside the fake root). Then the test proves only file absence and fakelab's `inactive` state, and the checker's `boot` class can't be run over them.
7. **Should `reconcile.yml` also rewrite `otelcol.yaml` (R4)?** Default: **no**. It isn't in the file list, and "only cleanup removes/restores more". This is a follow-up for B-112b-2.
8. **No `step:` names on the new tasks**, so the cleanup job steps stay as today. Default: **yes**.
9. **README / test comment update** (R9, §7.3). Default: **a follow-up** listed in COMMIT_MSG "Follow-ups" (Rama's README, or B-112b-2). Not done here: `deploy/**` is forbidden.
10. **Out of scope.** `/etc/default/daolab-ml`, `last-smoke.log`, the exporter and otelcol-contrib binaries, and `daolab-otel.service`. In steady state the tripwire doesn't see them or they are stable. Default: **out of scope**, listed as follow-ups.

STOP: Stage 0 is done. Waiting for review before any edit or test run.
