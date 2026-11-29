# B-110 Stage 0 — FINDINGS (read-only)

BASE `90e2925` (HEAD checked: `git log --oneline -3` → 90e2925, 072df2a, c134496). Worktree `~/b110`,
branch `b110`, clean. Nothing in the repo was changed. All file:line references are at BASE.

Stage 0 incident: one of my shell commands named the example settings file (a `git grep` on it). The
deny rule refused it. Nothing was read or printed. I stopped and reported, then read that file with
the Read tool once Akshay said to continue.

---

## 0. In one paragraph (simple version first)

Restore means: the user's CLI unwraps S and the API drops it in a 5-minute ticket. The engine's
restore job checks that the snapshot belongs to this booking, takes the ticket, and checks that S
really opens this snapshot. It then copies the sealed file to the DPU and pipes S over SSH into a
root script there. The script decrypts twice: first only to inspect every archive member, then to
extract with GNU tar. It clears setuid/setgid and deletes the sealed file. The interfaces Rama
merged are what the prompt says, with small notes (§1). I agree with DECISION 1 (take the ticket
first). Eight things need a decision before code (§9, each with a default). The three that matter
most:
- a crash during extraction must still quarantine (§4, Q-2);
- quarantining an active slot also blocks its IPs for good (§7, Q-5);
- a restore must be refused on a setup whose `snapshot_enabled` is 0, or the restored home is never
  wiped (Q-3).

---

## 1. Merged interfaces, verified at BASE

| Interface | Where | As the prompt says? | Notes |
|---|---|---|---|
| `tickets.take(user_id, public_id, now: datetime, mountinfo=DEFAULT_MOUNTINFO) -> bytes` | service/tickets.py:157-189 | yes | Reads, then `os.unlink` (185), then returns (189): S is never used before the unlink. Extra `mountinfo` parameter (158); `_check_dir` requires 0700, euid-owned, on tmpfs (55-67, 161). |
| `TicketError` str() | tickets.py:18, 24, 169, 173 | yes | Exactly `ticket:missing`, `ticket:ambiguous`, `ticket:invalid`. **An expired ticket is `ticket:invalid`** (178 → 186-188), not its own code; the file is unlinked. Ambiguous unlinks every match (170-173). |
| TTL 300 s on the file's mtime | tickets.py:15-16, 105-118, 178 | yes | `now.timestamp() - st_mtime` must be in [-5, 300]. A naive `now` would be read as local time. |
| Ticket content | tickets.py:87-102, 128-154 | — | `write` stores S without its trailing newline; `take` returns those bytes as stored. |
| `agecli.recipient_of(identity)` | service/agecli.py:101-104, 84-88 | yes | `age-keygen -y -`, identity on stdin (`input=`). Runs `version()` first (57-60: two more subprocesses). |
| `agecli.IDENTITY_RE`, `AgeError` | agecli.py:9, 26-30 | yes | `AgeError.message` is one fixed code (12-23). |
| `hostcheck.require_safe_swap()` | service/hostcheck.py:49-52 | yes | Raises `HostCheckError(UNSAFE)`. `snapshots_in_use(conn)` at :55. |
| `snapshots.paths(root, uid, public_id)` | service/snapshots.py:92-96 | yes | `{"age","key","hdr"}` under `<root>/u<uid>/`; `_pid` validates the public id (82-85). |
| hdr.json | snapshots.py:220-226, written at 426-427 | yes | Keys in this order: format, compression (`"gzip"`, :43), public_id, user_id, **setup (the setup NAME)**, hw_class, usecase, created_at, raw_bytes, age_sha256, s_recipient, profile (null). |
| Capture guards (rules to copy) | playbooks/files/daolab-capture.py | — | `_clean_abs` 144-152, `_sane` 155-159, `_within` 162-163, mountinfo 209-244, `_check_home` 249-259, `_same_tree` 290-314 (the "equal to skel" meaning: same names at every depth, same types, byte-identical regular files, same symlink targets; FIFOs/sockets/devices never equal). Children get `CHILD_ENV`, `/usr/bin/tar` (62-63). Signals 74, 319-345, 452-490. |
| Wipe guards | playbooks/files/daolab-wipe.py | — | Same rules, copied: `_check_paths` 136-143, `_check_skel` 146-164, mounts 182-206, `_check_home` 211-221, `_same_tree` 270-278. The wipe copies skel back owned by `--owner-uid`, with setuid/setgid dropped (header 11-17). |
| `runner.RESIDUE_KINDS` has `restore_incomplete` | service/runner.py:88-89 | yes | `CHECK_FOR_KIND["restore_incomplete"] = check_home` (90-93). |
| `engine._quarantine_setup` | service/engine.py:334-341 | yes | Also quarantines the reservation's IPs (see §7). |
| Migration 14: `restore` kind and `jobs.snapshot_id` | service/migrations.py:470, 484-501 | yes | The DB CHECK already allows `restore`; only `models.JOB_KINDS` (models.py:593) blocks it. |
| B-112b-1 `Lab.run` defaults | tests/test_playbooks.py:114-123 | yes | `daolab_dpu_root` = `<lab>/dpu-root`, `otel_agent_config` = `<lab>/etc/otelcol.yaml`. |

Engine, runner and models facts the restore job relies on:
- `EXPECTED_STATES` engine.py:120-125. `_run_job` 542-582 checks the state (553-557) and
  `method_for` (558-562) before dispatching. A kind not in the if-chain falls to the
  health_probe branch (578-580). A kind missing from `EXPECTED_STATES` raises KeyError at 553.
- `_claim` 521-539: single-flight per setup for `MUTATING_JOB_KINDS` (models.py:594, 650-661).
- `_run_pending` 702-704 runs jobs one after another. `tick` 709-729 owns `now`, but `_run_job`
  never receives it.
- `_context` 258-267: the runner context. Members come from `models.reservation_context`
  (models.py:442-470); the DPU is the member with `kind == "dpu"`; `access_login` (models.py:415).
- Crash recovery: `requeue_job` models.py:689-706 puts a stale running job back to `pending`,
  **keeping its recorded steps** and adding a `requeued` marker. Stale means no step for
  `DAOLAB_JOB_TIMEOUT_SEC` (default 1800; config.py:101; engine.py:176-184).
- `create_job` models.py:615-628 (kind check 619). `AUDIT_ACTIONS` models.py:528-535 (closed
  tuple). `audit` 538-551.
- `AnsibleRunner._play` runner.py:625-724:
  - extravars = context + `daolab_output_file` + `extra`;
  - the job dir `<artifacts>/job-<id>/run-<n>-<key>/`;
  - ansible-runner persists extravars in `env/extravars` there;
  - a failed task's `msg/stderr/stdout` (last 500 chars) becomes the job step detail and the job
    error (654-666, 710-716), so every failure message in the new playbook must be a fixed string.
- `PLAYBOOKS` runner.py:557-560; `method_for` 940-950.
- Pipelining is off: playbooks/ansible.cfg:19-24. With it off, a module argument lands in a file
  on the DPU, so S can never be an Ansible argument (as the prompt says).

---

## 2. How the playbooks reach the DPU today

- inventory/hosts.yml:25-30: `dpus` → `dpu-01`, `ansible_host: 10.68.0.190`,
  `ansible_user: dao-test`, `ansible_become: true`. No `ansible_port`, key file or ssh args.
  `inventory/host_vars/*.yml` and `group_vars/all.yml` set no `ansible_*` variable (grep: none).
- No known_hosts setting exists anywhere in the repo: Ansible uses ssh's defaults
  (`~/.ssh/known_hosts`, with host key checking on).
- become: the runner can hand Ansible a password file (`DAOLAB_BECOME_PASSWORD_FILE`,
  runner.py:884-886; config.py:52, 110). The repo records that `dao-test` has passwordless sudo
  (plan/10-backend-tasksheet.md:163; docs/sdp-blocker.md:116; inventory/host_vars/dpu-01.yml:19-21).
  `sudo -n` relies on that.
- **Board check of sudo (`sudo -n`, sudo I/O logging): done by Akshay by hand, 30 Nov 01:01.** His
  own record holds the results; this file doesn't restate or vouch for them.
- The setup → DPU mapping: playbooks/tasks/resolve.yml:46-49 takes the first member with
  `kind: dpu` (setups/tb-01.yml: `dpu-01`). `add_host` keeps that inventory host's vars (63-68).
- The B-109b capture delivers its script with `ansible.builtin.script` into the connecting
  account's remote tmp dir and runs it with `/usr/bin/python3 -I` (snapshot_capture.yml:30-32,
  128-141). It clears leftover `*.age` in its staging dir before each run (107-126) and deletes the
  sealed file in `always` (171-176). **The restore staging copies this pattern.**

**`lab`'s sudo drop-in** (asked for):
- The role writes exactly one line, `<login> ALL=(ALL) NOPASSWD:ALL\n`, mode 0440, checked by
  `visudo -cf` (playbooks/roles/dpu_access/tasks/main.yml:22-28). There is no `Defaults` line, so
  nothing sets `log_input` or `log_output`. The path is in roles/dpu_access/defaults/main.yml:23.
  No other playbook writes sudoers (grep `sudoers` in playbooks/: only these).
- Tests that catch a change:
  - **existing:** tests/test_playbooks.py:1114 asserts the drop-in's content is exactly that one
    line, so adding `Defaults log_input` to it fails the test;
  - **gap:** a *separate* drop-in, or an inventory/group var, wouldn't be caught. Proposal: a static
    test in tests/test_playbooks_restore.py (in the file list) that scans every file under
    `playbooks/` and `inventory/` for `log_input`, `log_output`, `iolog` (case-insensitive) and
    expects 0 hits;
  - **on the board itself:** the tripwire `sudo` class fingerprints `etc/sudoers` and
    `etc/sudoers.d` (playbooks/files/daolab-tripwire.py:286), so a hand-added rule shows against
    the baseline once production baselines exist (still OPEN, R-3).

---

## 3. DECISION 1: take the ticket first. **Verdict: I agree with the default.**

Why the old draft's order ("stage, then take") fails:
1. The TTL clock starts when the API writes the ticket, not when the engine takes it. `take()`
   compares `now` with the file's **mtime** and refuses anything older than 300 s
   (tickets.py:15, 114-117, 178).
2. Before the restore job even starts, it waits:
   - up to one engine interval (`DAOLAB_ENGINE_INTERVAL_SEC=60` in the example file, config.py:84);
   - for every job ahead of it in the same tick, run one after another, oldest first
     (engine.py:702-704, models.py:642-647). A cleanup on another setup can take minutes;
   - possibly another tick: a mutating job on the same setup makes `_claim` return `busy`, and the
     job stays pending for the next tick (engine.py:521-546).
3. Staging 512 MiB at the measured laptop link took 3 min 31 s for the same size (E-8, task list
   §6; ~2.5 MB/s). Staging first spends about 70% of the 300 s on the copy alone. Add the waits
   above and the take expires most of the time.

With take first:
- the only wait before the take is the queue in (2);
- S then lives in the engine's memory during staging, for minutes rather than seconds. That memory
  is covered by the E-2 swap prerequisite, which is why I also propose calling
  `require_safe_swap()` right before the take (Q-7);
- the job fails with the exact `ticket:*` code, nothing staged, if the take fails.

Remaining risk (B-107/B-108b, not B-110): even with take first, a job queued behind long jobs can
miss the 300 s. The user then retries. Worth telling Rama: a busy tick can make restores fail with
`ticket:invalid`.

Which clock: the engine must call `take()` with the **wall clock at that moment**
(`datetime.now(timezone.utc)`, through a small module-level clock the tests replace). The tick's
`now` can be minutes stale by the time the job runs. The mtime is wall-clock time.

---

## 4. Job state table

Legend: T = ticket file (tmpfs), C = staged ciphertext `/var/lib/daolab/restore/<pid>.age`,
R = staged script. "Replay" = crash recovery requeues the job after 1800 s idle (models.py:689-706).

| # | Step | DB (job / reservation / snapshot) | DPU files | /home/lab | A crash here leaves | Recovery |
|---|---|---|---|---|---|---|
| 0 | B-108b writes T and creates the job (`snapshot_id`) | pending / active / saved | — | owner's (equal to skel, checked by the API) | T on tmpfs | sweeper removes T after 300 s (X-WIRE) |
| 1 | `_claim` (single-flight) | running | — | untouched | job running, T | replay: T expired → `ticket:invalid`/`missing` → failed. Fine: nothing done |
| 2 | `EXPECTED_STATES["restore"] = ("active",)` | failed if not active | — | untouched | — | — |
| 3 | Checks A: row by `jobs.snapshot_id`; owner, setup, `saved`, unheld (Q-1), setup snapshot-enabled (Q-3); 3 files exist; hdr.json strict | failed `restore:<code>` | — | untouched | — | as 1 |
| 4 | `require_safe_swap()` (Q-7) | failed `swap_unsafe` | — | untouched | — | as 1 |
| 5 | `tickets.take` → S in memory, T unlinked | failed `ticket:*` | — | untouched | S gone with the process | replay → `ticket:missing` → failed. Nothing staged |
| 6 | `recipient_of(S) == hdr s_recipient` | failed `snapshot_key_mismatch`; `del S` | — | untouched | — | as 5 |
| 7 | stage (snapshot_stage.yml): C + R, sha256 of C == hdr `age_sha256`, lab uid looked up | step `stage` | C, R | untouched | C, R on the DPU | replay → `ticket:missing`. C/R stay until the next stage run (§6) |
| 8 | **step `restore_started`** recorded (the crash marker, Q-2) | step | C, R | untouched | marker in `jobs.steps` (kept by requeue) | replay sees the marker → `restore_incomplete:<pid>` + quarantine, without contacting the DPU |
| 9a | run_root, pass 1 (inspect only) | — | C | untouched | if ssh dies: the script gets SIGHUP → kills age, deletes C | as 8 (the home is in fact untouched, but the controller can't know) |
| 9b | run_root, pass 2 (tar -x, then setuid/setgid clear) | — | C until `finally` | **being written** | partial home; C deleted in `finally` if the script got a signal | as 8 |
| 10 | `del S`; parse the one JSON line | — | — | restored / unchanged / partial | — | — |
| 11a | restored → audit `snapshot_restore`; (B-111 hook, skipped) | succeeded | — | restored | — | — |
| 11b | refused → no residue | failed `restore_refused:<reason>` | — | untouched (script guarantee) | — | — |
| 11c | partial / transport error / timeout / bad JSON → residue + quarantine; unstage (best effort) | failed `residue after restore: restore_incomplete:<pid>` | C removed by the script or by unstage | partial | — | — |

The snapshot row is never written in any step. Tests compare the row before and after every case.

Two crash gaps the table exposes (Q-2):
- **Today, a replay after step 8 would quietly fail with `ticket:missing`, with no quarantine.**
  That's why the marker step exists: on a replay, `restore_started` in `jobs.steps` means "assume
  partial".
- If the slot ends before the replay (1800 s later), `_run_job` fails the job on
  `EXPECTED_STATES` (553-557) before my code runs, so the marker is never read. The end-of-slot
  cleanup then captures the partial home as a new snapshot, and retention can prune an older good
  one (snapshots.py:350-363). I can't close that inside B-110 without touching the generic
  state check in `_run_job` (engine.py is in the list, but this changes the existing dispatch).
  Default: leave it, and record it as a follow-up.

---

## 5. Inventory parsing: **`yaml.safe_load` of `DAOLAB_INVENTORY`, not `ansible-inventory --list`**

- PyYAML is a core dependency (pyproject.toml:15); ansible-core is only an extra (31-33). The
  engine must not need ansible just to find a host.
- `safe_load` does no templating. The inventory already holds a Jinja string
  (`"{{ ansible_playbook_python }}"`, inventory/hosts.yml:19). `ansible-inventory` would template
  it. That's the P-0 class of problem, plus a subprocess per job.
- JSON is YAML, so the Lab harness's `hosts.json` (tests/test_playbooks.py:96-104) parses the same
  way.

Rules (fail closed with fixed codes, `dputransport:*`):
- the DPU name = the one member with `kind == "dpu"` in the reservation context (exactly one, same
  as resolve.yml:48);
- find that host under `all` (recursing through `children`); found 0 times or with conflicting
  values → refuse;
- `ansible_host` must be an IPv4 address or a strict hostname; `ansible_user` must match
  `^[a-z_][a-z0-9_-]{0,31}$`; any value containing `{{` → refuse;
- refuse when the host or its groups set anything that would make ssh go elsewhere than Ansible
  does: `ansible_port`, `ansible_ssh_*`, `ansible_connection` other than `ssh`, `ansible_host_key_checking`.
  Today none is set. Also read `inventory/host_vars/<name>.yml` and `group_vars/{all,dpus}.yml`
  for those keys, so a later override is caught rather than silently ignored.

---

## 6. Stale staged ciphertext: who cleans it

1. **daolab-restore.py**, in `finally`: deletes C in every case, including SIGTERM/SIGINT/SIGHUP
   (ssh dropping gives SIGHUP), like capture (daolab-capture.py:452-490).
2. **The engine**, when staging or the transport fails, calls `runner.unstage(...)`: the same
   snapshot_stage.yml with `daolab_restore_unstage: true`. It removes `<pid>.age` and the script,
   best effort, and the job result doesn't depend on it.
3. **The next snapshot_stage.yml run** first removes every leftover `*.age` in the restore dir
   (count only), as snapshot_capture.yml:107-126 does for capture.

Gap: if the engine dies at step 7, C (ciphertext only, root 0600) stays until the next restore on
that board.
- Neither cleanup.yml nor the tripwire sees it: the tripwire's `daolab` class covers only
  `etc/daolab` (daolab-tripwire.py:439-440).
- Closing it needs `playbooks/cleanup.yml` (or a tripwire class change), both outside the file
  list. Default: not in B-110; a follow-up line in the commit message. It's ciphertext only, and
  the next restore removes it.

Where R goes: `/var/lib/daolab/restore/daolab-restore.py` (root 0600; python3 doesn't need the
exec bit). The restore dir is root 0700. The leftover cleanup matches `*.age` only, so it never
removes R mid-use. Note: Ansible's `copy` with become goes through the connecting account's remote
tmp dir, so C briefly sits in `dao-test`'s `~/.ansible/tmp` before the root move. Ciphertext only;
recorded so nobody is surprised.

---

## 7. Quarantine while the reservation is still active

What `_quarantine_setup` does (engine.py:334-341):
- **`ipam.quarantine_reservation`**: every `leased` IP of the slot becomes `quarantined`
  (ipam.py:113-118). Those IPs are still in use by the slot's VMs;
- the setup becomes `quarantined` if it was `available`.

What follows:
- The owner keeps working; only provisioning starts are gated (models.py:513-525, B-18). The next
  booking on the setup won't start.
- At the end of the slot, a clean cleanup calls `ipam.release` (only `leased` rows,
  ipam.py:105-110), moves the reservation to `released`, and `_maybe_free_setup` frees the setup,
  because a released reservation is never "dirty" (engine.py:344-348, models.py:513-525).

So:
- **the setup's quarantine lifts by itself at the end-of-slot cleanup.** On a snapshot-enabled setup
  that cleanup captures the partial home and wipes it, so "lifts after a clean re-run" roughly
  holds;
- **but the slot's IPs stay `quarantined` forever:** only `ipam.clear` (reconcile/force-clean)
  frees them, and no reconcile runs for a released reservation.

Default (Q-5): for restore, quarantine the **setup only**
(`models.set_setup_availability(..., "quarantined")` under the same "leave maintenance alone"
rule), not the IPs. That needs a small restore-specific helper in engine.py next to
`_quarantine_setup`; `_quarantine_setup` itself stays unchanged. The alternative is to call
`_quarantine_setup` exactly as the prompt says and accept the IP leak.

---

## 8. Python 3.10 tarfile and GNU tar (probed in the scratchpad, Python 3.10.12 = the DPU's)

- `tarfile` has the PEP 706 backport on 3.10.12 (`data_filter` exists), with
  `TarFile.extraction_filter` = None (no default filter). **We don't use it:** tarfile only reads
  (`r|`), and GNU tar extracts.
- Streaming mode `r|` works from a non-seekable pipe. In-process gzip (`zlib.decompressobj(31)`)
  feeding a reader gave the same members. Members come in archive order, once; iterate once.
  - **Pass 1 must read the decrypted stream to EOF.** tarfile stops at the end-of-archive blocks,
    but age only reports a truncated or tampered ciphertext at its end. Then check `age rc == 0`,
    gzip `eof` (which also checks the CRC) and no trailing data.
- What GNU tar 1.34 produces with capture's flags (`--one-file-system --numeric-owner --acls --xattrs -C home -cf - .`):
  - PAX format (`format 2`) with atime/ctime/mtime pax headers;
  - the first member is `.` (the home itself), then `./name…`;
  - a hardlink's linkname is the earlier member's name (`./hl`): tar emits the first copy as a
    regular file, so "hardlink target = an earlier member" always holds for a genuine archive;
  - symlink linknames are raw (relative to the member's dir).
- Extraction with the prompt's flags (`--numeric-owner --same-owner --same-permissions --no-overwrite-dir -C home -xf -`):
  - `--no-overwrite-dir` keeps the home directory's own owner and mode when `.` is extracted (the
    reason for the flag);
  - **setuid survives** (`-rwsr-xr-x` after extraction), so the clearing step is needed;
  - **as non-root, a uid-0 member makes tar exit 2** while the other members still land. Tests:
    the round trip uses own-uid members only (uids checked through a tarfile listing, as the
    prompt says), and a uid-0 member is a natural way to exercise `partial` without faking tar.
- `--acls`/`--xattrs` are **not** in the restore argv, so ACLs and xattrs captured by B-109a are not
  restored. That includes `security.capability` (file capabilities, as dangerous as setuid), so
  leaving them out is arguably right. It should be a stated decision (Q-6). Not verified here: GNU
  tar's message or rc when it meets `SCHILY.xattr` headers without `--xattrs` (no `setfattr` on
  this laptop). Stage 1 builds such a header with tarfile and pins the behaviour in a test.
- Available on the laptop: GNU tar 1.34 has `--no-overwrite-dir`, `--same-owner`,
  `-p/--same-permissions`, `--numeric-owner`, `--keep-directory-symlink`, `--acls`, `--xattrs`
  (same version as the board, session notes §2.7).

Script rules I'll implement (decision points in §9):
- Member names: strip one leading `./`. `.` is allowed only as the first member, as a dir. Refuse
  an empty name, an absolute name, any `..` component, control characters and **duplicate names**
  (capture never produces them; refusing duplicates closes the "redefine a path" variants).
- Types: regular (`0`/`\0`), dir, symlink, hardlink. Everything else refused (char/block devices,
  FIFOs, contiguous, GNU sparse/multivolume).
- Symlink: `normpath(join(dirname(name), target))` must be relative and not start with `..`; an
  absolute target is refused.
- Hardlink: the normalized target is an earlier **regular-file** member.
- Through-symlink: no proper prefix of a member's path is an earlier symlink member.
- Cap: the raw decompressed bytes **and** the sum of member sizes are each <= `--cap-bytes`.
- setuid/setgid clearing:
  - walk the home without following symlinks (`O_NOFOLLOW` + `fchmod` on regular files and dirs);
  - run it whenever pass 2 started, in `finally`, so a partial extraction is cleared too.

Reasons for refusals, so each hostile-archive test can name its own: `name_unsafe`, `type_unsafe`,
`symlink_escape`, `through_symlink`, `hardlink_unsafe`, `duplicate_member`, `cap_exceeded`; plus
`bad_args`, `path_unsafe`, `home_missing`, `home_not_dir`, `home_owner`, `mount_under_home`,
`home_not_empty`, `bad_identity`, `bad_compression`, `ciphertext_unsafe`, `age_failed`
(a wrong S lands here), `gzip_failed`, `tar_failed`, `interrupted`.

---

## 9. Questions, each with the default I'll use if you don't say otherwise

| # | Question | Default |
|---|---|---|
| Q-1 | Check A doesn't say "unheld". DDL v4.1 §4.3 (B-104-DDL.md:579-596, "list, restore and download see only saved rows without a hold") and B-108b both require it. Add it? | **Yes:** `delete_after IS NULL`, else `restore:snapshot_held` |
| Q-2 | Crash after the DPU run starts: replay would fail quietly with `ticket:missing` (§4). Add the `restore_started` marker step and treat a replay that finds it as `restore_incomplete` + quarantine? | **Yes.** The slot-ended-before-replay gap stays a follow-up |
| Q-3 | Refuse a restore when the setup's `snapshot_enabled = 0`? Otherwise the end-of-slot cleanup takes the flag-off path (engine.py:351-353), never wipes the restored home, and the next user sees it. | **Yes:** `restore:snapshots_off`, before the ticket |
| Q-4 | ssh joins the remote command into one string that `dao-test`'s login shell parses, so "no shell" is only true locally. | Validate every remote argument against `^[A-Za-z0-9._/=:-]+$` (public_id hex, fixed paths, digits, `gzip`) and refuse otherwise; no quoting needed, and the recorded argv stays exactly the prompt's |
| Q-5 | Quarantine on `partial`: `_quarantine_setup` as is (leaks the slot's IPs, §7), or setup flag only? | **Setup flag only**, via a restore-specific helper; `_quarantine_setup` unchanged |
| Q-6 | ACLs/xattrs are not restored (`--acls --xattrs` absent), which also means no `security.capability`. Keep it that way? | **Keep**; say it in the commit message |
| Q-7 | Call `hostcheck.require_safe_swap()` in the job just before `take()` (Rama 23 Nov: "before ticket issue and before any destructive step")? | **Yes**; on failure don't take, `swap_unsafe`, and the sweeper removes T |
| Q-8 | Audit only `restored` (prompt), or every outcome after checks A, like `audit_capture` (snapshots.py:300-306)? | **Every outcome**: `snapshot_restore {snapshot_id, public_id, status, reason, files}` |
| Q-9 | `python3` in the argv: sudo's secure_path resolves it. | **`/usr/bin/python3`** explicitly, as snapshot_capture.yml:138 does |
| Q-10 | Settings to add (paths/flags; G-3 regex `secret|token|password|passphrase`, tests/test_secret_env_rule.py:15, stays green; `.env.example` lockstep tests/test_config.py:92-103) | `ssh_known_hosts` = `DAOLAB_SSH_KNOWN_HOSTS`, default `~/.ssh/known_hosts` (what Ansible uses today; must be an absolute path after `~` expansion and exist); `restore_timeout_sec` = `DAOLAB_RESTORE_TIMEOUT_SEC`, default 900, must be > 0 and < `job_timeout_sec` (otherwise a second engine could requeue a job silent inside `run_root`) |
| Q-11 | ssh's environment | A minimal env: `PATH`, `HOME`, `LC_ALL=C`, and `SSH_AUTH_SOCK` only if set; never `os.environ` wholesale. Tests record it and check that S is absent |
| Q-12 | LocalTransport for tests | Runs `[python, "-I", script] + args` locally (drops `ssh … sudo -n`), with the same stdin. `python` is configurable (tests/dpu can use the 3.10 venv), plus an optional path prefix that maps the fixed DPU paths under tmp_path |
| Q-13 | When the job fails before `take()` (checks A, state, swap), the ticket stays on tmpfs for up to 300 s. tickets.py has no "discard without reading" and is Rama's file. | Leave it to the sweeper; mention it to Rama |
| Q-14 | Where the lab uid comes from (`--owner-uid`) | snapshot_stage.yml looks it up (`getent`, as snapshot_capture.yml:85-98) and returns it in its JSON report `{"staged": true, "owner_uid": n}`; the engine passes it on. Validated digits |
| Q-15 | `method_for(rn, "restore")` | Returns `rn.stage`; a runner without `stage` raises `RunnerError` (so the job fails before the ticket is taken). Existing kinds unchanged, with a test that pins them |

### 9.1 Answers (Akshay's review, 30 Nov) — these govern Stage 1 onward

- DECISION 1: take the ticket first, checked against the real clock at the moment of take (not
  the tick's start time). The queue-delay risk goes under "For Rama".
- Q-1: refuse a held snapshot (DDL §4.3).
- Q-2: record a `restore_started` step just before the DPU run; a replayed job that finds it goes
  to restore_incomplete + quarantine, never ticket:missing. Tested.
- Q-3: refuse a restore on a setup with snapshot_enabled = 0 (fixed code), before anything runs.
  Tested.
- Q-4: strict per-argument allowlist before ssh runs; a hostile value is refused (test).
- Q-5: in the restore path, quarantine only the setup, not the slot's leased IPs; every other
  caller of `_quarantine_setup` unchanged (both tested). Plus a test: partial restore -> setup
  quarantined -> clean end-of-slot cleanup -> setup free and the IPs released as normal.
- Q-6: do NOT restore ACLs or xattrs in this version (tar flags as planned). Commit message: a
  known limitation; capture still saves them, so a later version can restore them without new
  snapshots. Test that a `security.capability` xattr in the archive is not restored, if the test
  machine allows setting one; otherwise say why not.
- New: the restore script refuses to read S unless it runs as root (euid 0), except in tests via
  an explicit test-only flag the engine never passes; a test checks that the engine's argv never
  contains it.
- The board-check line in §2 stays as written. The sudoers scan test goes into
  tests/test_playbooks_restore.py.
- Inventory: `yaml.safe_load`, refusing `ansible_port` / `ansible_ssh_*` as proposed.
- Leftover ciphertext after an engine crash mid-staging: Follow-ups (cleanup.yml, B-112b-2).
- Q-7 .. Q-15: no objection raised; the defaults above apply.

Things in the prompt I checked and found consistent: rules 7/8, the SPEC list, E-5/E-6 wording
(errata lines E-5, E-6), DDL §3.8/§4.1-§4.4, Q-SSH/Q-RESTORE/Q-MEMBERS/Q-E15 (task list §6), §5.5,
§5.8. Q-1 and Q-3 are gaps in the prompt, not contradictions with the plan.

---

## 10. Security notes (no action needed; for the record)

- During the slot, `lab` has passwordless sudo (roles/dpu_access/tasks/main.yml:26). The owner is
  root on the DPU while S is there, so they could read S or the staged files. That only exposes
  their own snapshot, which they can already open with their identity. The script's guards protect
  the board from a bad archive and from mistakes, not from the owner. Persistence past the slot is
  the tripwire's job (B-112).
- Where S goes: ticket (tmpfs) → engine memory → `age-keygen -y -` stdin (agecli) → ssh stdin →
  sshd → sudo → the script's stdin → each age's stdin (passes 1 and 2). It is never in argv
  (sudo logs the command line: paths and the public id only), env, extravars, job dirs or logs.
- The same ciphertext is decrypted twice. Between the passes, root on the DPU (the owner) could
  swap the file. That's moot for the same reason. Cheap mitigation: check `st_dev`/`st_ino` of the
  ciphertext before pass 2.

STOP — waiting for review.

---

## 11. Follow-ups (after the build, 30 Nov)

1. **Ciphertext left by an engine that died mid-staging** (decided: follow-up). It stays in
   `/var/lib/daolab/restore/` (root 0600, ciphertext only) until the next restore on that board,
   whose staging removes every leftover `*.age` first. Closing it needs `playbooks/cleanup.yml`
   (B-112b-2). The tripwire's `daolab` class covers `etc/daolab` only
   (daolab-tripwire.py:439-440).
2. **A replay after the slot ended** is failed by `_run_job`'s generic state check
   (engine.py, the `EXPECTED_STATES` check) before the restore reads its `restore_started` marker,
   so it is not quarantined. The end-of-slot cleanup captures and wipes the partial home as usual.
   Closing it means touching the shared dispatch; not done in B-110.
3. **ACLs/xattrs on restore** (Q-6): not restored in this version; capture still saves them.
4. **For Rama:**
   - the queue delay against the 5-minute TTL (§3);
   - a ticket left for the sweeper when a job fails before the take (Q-13).
5. **Found while building, fixed, covered by tests:**
   - the script now deletes the ciphertext even when the compression value is malformed;
   - on a gzip/tar format error it reads age to EOF for age's real exit status. Killing age first
     had made every format error look like `age_failed`.
