# Phase 9 sign-off: workspace snapshots on the real board

**Template.** Every result and signature is blank on purpose. The people who ran or checked a step fill it in by
hand, in a copy, never in this file. No setup may have snapshots enabled before both people have signed
(design v1.1 §10.2).

How to run each step, and what it needs first: `scripts/acceptance/README.md`. The commands below leave out the
file options explained there. Record only counts, states, ids, public ids, hashes and times. Never write down
a token, an identity, S or a file name from a home.

## The run

| | |
|---|---|
| Date and time (UTC) | |
| Setup, board, hw_class (expected `sdp-pf1-vf8`) | |
| Controller host and commit | |
| Tripwire baseline version | |
| Use case or use cases run | |
| Operator | |
| Second admin (a different person) | |

## Before the board run

| # | Check | Command or source | Expected | Result | Operator | Second admin |
|---|---|---|---|---|---|---|
| 0.1 | The mock groups (§10.1) | `scripts/acceptance/mock_suite.sh` | every row `ok`, on both venvs | | | |
| 0.2 | Quotas and key rotation, which 0.1 does not cover | the B-108a and B-106b tests | passed, and in a mock group | | | |
| 0.3 | The controller's swap (E-2) | the engine's startup check | swap is off, encrypted or zram | | | |
| 0.4 | age on the controller and the board | `age --version` on each | `v1.1.1` on both | | | |
| 0.5 | The baseline | Rama's production `sdp-pf1-vf8.json` | in place; a normal cleanup says `tripwire:ok` | | | |
| 0.6 | The current home (E-13) | the legacy-home decision for this setup | decided; the home equals skel before row 1 | | | |
| 0.7 | The board is booked for testing | the booking | nobody else uses it | | | |

## Real-board items (§10.2)

| # | Item | Command | Expected | Result | Operator | Second admin |
|---|---|---|---|---|---|---|
| 1 | **A->B->A** | `scripts/acceptance/aba.py --board-booked-for-testing ...` | one new `saved` snapshot; B has `differ=0` and `tree=0` and is refused A's key; both manifest hashes are equal; `A->B->A: PASS`; every slot released | | | |
| 1a | Login before a restore | B's line in row 1 | `login_files=0`; if it is 1, Rama's decision is written here | | | |
| 2 | **512 MiB timing** | `scripts/acceptance/timing.py`: `capture`, `fetch`, `finish`, `compare` | `fits=1` with the real `DAOLAB_CLEANUP_MIN` and `DAOLAB_JOB_TIMEOUT_SEC`; `/tmp/daolab-timing` is gone | | | |
| 3 | **Board readback** | `scripts/acceptance/readback.py`: `collect` before and after a restore, then `compare` | `problems=0`, `unsafe` and `replayed` above 0, `readback: PASS` (so VF counts are unchanged) | | | |
| 4 | **Plant matrix**: each class is found, then removed | `scripts/acceptance/plant_matrix.py run --board-booked-for-testing --log ...` | the class table below | | | |
| 5 | **Plant matrix**: quarantine | on the idle board `plant_matrix.py hold ...`, then book a slot and end it | the setup is quarantined, with `tripwire:<class>:1` for each held class | | | |
| 6 | **Plant matrix**: only a clean re-run clears it | force-clean while the plants are still there, then `plant_matrix.py recover ...`, then force-clean again (never `skip_verify`) | still quarantined after the first; `tripwire:ok` from `recover`; available after the second | | | |
| 7 | The board is back at its baseline | `plant_matrix.py recover ...` again, at least 5 minutes later | `no open plants; tripwire:ok` | | | |
| 8 | Snapshots are still off | the setup's snapshot flag | off until this page is signed | | | |

### Plant classes (row 4)
For each real class, the expected line is `<class>: found tripwire:<class>:1, removed, tripwire:ok`.
Q-PLANTS: `boot` and `kmod` run only with `--mock`.

| Class | Where | Result | Operator | Second admin |
|---|---|---|---|---|
| `identity` | board | | | |
| `sudo` | board | | | |
| `ssh` | board | | | |
| `sched` | board | | | |
| `boot` | **mock only** (`run --mock`) | | | |
| `bin` | board | | | |
| `kmod` | **mock only** (`run --mock`) | | | |
| `mount` | board | | | |
| `proc` | board | | | |
| `tmp` | board | | | |
| `daolab` | board | | | |

## Stop the run if
- a secret, a token, S or a file name from a home appears anywhere;
- B can see any of A's files, snapshots or keys;
- a save fails but the home is wiped anyway;
- an un-plant fails, or the board does not return to `tripwire:ok`;
- an unsafe device or a VF count has changed.

Keep the logs, write down which row it was, and tell Rama. A failed row stays failed: run it again in a new
copy of this page.

## Open points and exceptions
Each needs a reason and a name. A skipped row is an exception, not a pass.

| Row | What and why | Accepted by |
|---|---|---|
| | | |

## Human sign-off
Signing means: I ran or watched the steps above, the results are what I saw, and every exception is listed.

| Role | Name | Date (UTC) | Signature |
|---|---|---|---|
| Operator | | | |
| Second admin | | | |
