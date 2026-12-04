# Phase 9 acceptance tools (B-114-tools)

These tools prove Phase 8 on the real board (design v1.1 §10.2) and run its mock groups (§10.1). A person
runs the board steps by hand and signs `docs/acceptance/p9-signoff.md`. CI only tests the tools on fakes.

| Tool | What it does | Where it runs | Changes the board? |
|---|---|---|---|
| `mock_suite.sh` | the §10.1 groups on both venvs, as a table | dev machine | no board |
| `aba.py` | A saves, B sees nothing, A restores | controller | yes: three bookings |
| `timing.py` | times a full-size save | board and controller | only `/tmp/daolab-timing` |
| `readback.py` | drivers, VF counts and hugepages against the profile | board and controller | no |
| `plant_matrix.py` | one plant and un-plant per tripwire class | controller | yes: plants |

The 30-user capacity test is `tests/test_acceptance_capacity.py`. The `lifecycle` group and CI run it. It covers
headroom and retention only: the quotas need B-108a.

## Before any board step
- The board is booked for testing, and nobody else uses it. `aba.py` and `plant_matrix.py` refuse to start
  without `--board-booked-for-testing`. **A deploy stops nginx-tls until the slot ends.**
- The controller passes the swap check (E-2). The laptop does not.
- B-108a and B-108b are deployed. Until then `aba.py` stops with "needs B-108a" or "needs B-108b", before it
  books anything.
- age v1.1.1 is on the controller and the board. A and B are different users with active keys.
- For the plants: `sdp-pf1-vf8.json` (production, from Rama) is in `--tripwire-dir`, and at least one cleanup
  has run with it, because that stages the checker.
- Each token, private ssh key and A's identity is in its own file of yours with mode exactly 0600. Only paths
  go on the command line. Each ssh key has its `.pub` file next to it.
- The board's host key is already in the known_hosts file. The tools never accept a new one.

Run the controller commands from the repo root with the venv's python. Every tool exits 0 only on success.

## 1. Mock groups
```
scripts/acceptance/mock_suite.sh                 # ./.venv and ./.venv-220
scripts/acceptance/mock_suite.sh --list          # which file is in which group
```
Expected: every row says `ok`. **A new test file must be added to a group in the script**, or
`tests/test_acceptance_tools.py` fails and names the file. Test files older than Phase 8 are exempt.

## 2. A->B->A
```
.venv/bin/python scripts/acceptance/aba.py --board-booked-for-testing --api http://127.0.0.1:8080 \
  --setup tb-01 --usecase vpp --known-hosts ~/.ssh/known_hosts \
  --a-token-file A.token --a-ssh-key A.key --a-identity-file A.identity \
  --b-token-file B.token --b-ssh-key B.key [--admin-token-file ADMIN.token]
```
- The API must be https, or http on loopback, because the restore request carries S.
- With `--admin-token-file`, snapshots are turned on for the run and off again at the end, because the
  sign-off comes before any enablement. Without it, an admin must already have turned them on.
- **It stops before writing if A's first home differs from skel.** That is a legacy home (E-13), which a
  save would put into A's snapshot and then wipe.
- **Restore before any login.** A restore needs a home that equals skel, and on Ubuntu a login may create
  `~/.cache/motd.legal-displayed` (not checked on this board). B's check counts exactly that empty file as
  `login_files`, and anything else as `differ`. If B's line says `login_files=1`, tell Rama: a real user who
  logs in before restoring would be refused.
- The slots are always ended. If that or turning the flag off fails, the line says BY HAND: do it then.

## 3. Timing
Copy `timing.py`, `daolab-capture.py` and `daolab-wipe.py` into one directory on the board. `$RECIPIENT` is any
user's public `age1...` recipient.
```
board (dao-test)$ python3 timing.py capture --scripts . --recipient "$RECIPIENT"
controller$       .venv/bin/python scripts/acceptance/timing.py fetch --inventory inventory/hosts.yml \
                    --ansible-config playbooks/ansible.cfg --dest-dir <a dir on snapshot_root's disk>
board (dao-test)$ python3 timing.py finish --scripts .
anywhere$         python3 timing.py compare --capture-sec N --fetch-sec N --wipe-sec N --verify-sec N \
                    --other-sec N
```
- If sudo on the board needs a password, give `fetch` `--become-password-file PATH`.
- **Always run `finish`**, even if the fetch failed. It removes `/tmp/daolab-timing`.
- For `--other-sec`, use `cleanup_sec` from `aba.py`: an almost empty save plus the rest of the cleanup job.
- Use the board's real `DAOLAB_CLEANUP_MIN` and `DAOLAB_JOB_TIMEOUT_SEC` if they are not 10 and 1800
  (`--cleanup-min`, `--job-timeout-sec`). Pass = `fits=1`.
- The fetch is Ansible's, with become, as in production. The scp time measured on 24 Nov is not comparable.

## 4. Readback
`aba.py` ends its slot right after its check, so do this in a separate booking by the snapshot's owner, with the
**same use case** as the snapshot (otherwise the replay is skipped). Wait until it is active, then:
```
board$       python3 -I readback.py collect > before.json
             (the owner restores, without logging in first; wait for the job to succeed)
board$       python3 -I readback.py collect > after.json
controller$  .venv/bin/python scripts/acceptance/readback.py compare --hdr <public_id>.hdr.json \
               --before before.json --after after.json --host-vars inventory/host_vars/dpu-01.yml
```
Expected: `problems=0` and `readback: PASS`, with `unsafe` and `replayed` both above 0. hdr.json holds no user
data. If the replay was skipped (another use case, or `DAOLAB_ALLOW_DESTRUCTIVE` off), nothing is proved.

## 5. Plant matrix
Try it without a board first. This runs all 11 classes, with the real checker on a fake board:
```
python3 scripts/acceptance/plant_matrix.py run --mock --log /tmp/mock-plants.log
```
On the board, in this order, **with the same `--log` every time**:
```
PM=".venv/bin/python scripts/acceptance/plant_matrix.py"
$PM run --board-booked-for-testing --log plants.log        # each class: found, removed, ok
$PM hold --board-booked-for-testing --log plants.log       # idle board: plants all nine, leaves them
   (book a slot, wait until it is active, end it: the setup must be quarantined, with
    tripwire:<class>:1 for all nine)
   (an admin runs force-clean, with verification: still quarantined)
$PM recover --board-booked-for-testing --log plants.log    # removes them; must end in tripwire:ok
   (an admin runs force-clean again: the setup must be available)
```
- **Run all three only while the setup is idle**: no slot and no job, so the board is at its baseline. `run` and
  `hold` need `tripwire:ok` before they plant. In a live slot the deployed use case is usually a difference,
  so they would refuse and plant nothing. That is why `hold` comes before the booking.
- End that slot within 6 h of `hold`, because the `proc` plant then ends by itself.
- **After any error or Ctrl-C, run `recover`** with the same log. It is safe to repeat. If a plant's answer was
  lost, the plant stays open in the log even when the board says it is absent, because it could still arrive.
  Wait 90 s before `recover`, then run `recover` **again** a few minutes later: its check must still say
  `tripwire:ok`. A board that hung could in theory start the plant even later.
- Never delete or edit the log while it has open plants.
- Never use `skip_verify`. It is refused for tripwire residue.

Every plant is new, has a random name (`ID` = `daolab-plant-<16 hex>`), is made by root and has no effect. The
un-plant removes it only if it is still exactly as planted; otherwise it stops with `not_ours`.

| Class | Plant | Why it has no effect | Real board |
|---|---|---|---|
| `identity` | `/etc/profile.d/ID.txt` | shells read only `*.sh` there | yes |
| `sudo` | `/etc/sudoers.d/ID.disabled`, a comment, 0440 | sudo skips names with a dot | yes |
| `ssh` | `/etc/ssh/ID` | sshd does not read it | yes |
| `sched` | `/etc/cron.d/ID.disabled`, a comment | cron skips names with a dot | yes |
| `boot` | `/etc/systemd/system/ID.service` | - | **mock only** |
| `bin` | `/usr/local/bin/ID`, 0644 | not executable | yes |
| `kmod` | `/etc/modprobe.d/ID.conf` | - | **mock only** |
| `mount` | a 4 KiB read-only tmpfs on `/var/lib/daolab/ID` | empty | yes |
| `proc` | a copy of `sleep` in `/var/lib/daolab/ID`, running as root | only sleeps; ends after 6 h | yes |
| `tmp` | `/var/tmp/ID` | a small text file | yes |
| `daolab` | `/etc/daolab/ID` | nothing reads it | yes |

If `proc` has ended by itself, its files remain until `recover`.

## What the tools print
Counts, states, ids, public ids, class and role names, page sizes, times, hashes and fixed codes. Never tokens,
S, identities, response bodies, or file names from the board. Two files hold more, so keep them local:
- the plant log has the plants' random names;
- `readback.py collect` prints PCI addresses and driver names.
