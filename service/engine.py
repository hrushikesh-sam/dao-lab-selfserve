"""Engine — the loop that turns bookings into running reservations (B-23).

`python -m service.engine` runs ONE tick and exits (systemd-timer friendly);
`python -m service.engine --loop` ticks every DAOLAB_ENGINE_INTERVAL_SEC.

A tick walks the reservations in a fixed order:

  1. ready  -> active        when start_at has passed
  2. active -> cleaning      when end_at has passed (and queues a `cleanup` job whose first
                             step, `terminate-user`, kills the DPU's `lab` sessions so access
                             is revoked at the end of the slot — plan/09 §7, B-53)
  3. queued -> provisioning  at start_at - lead, if the setup is available, not held, and
                             has no cleanup / reconcile job outstanding (B-94: the
                             reservation of a failed deploy is terminal, so `held_by`
                             does not see it while its cleanup is still queued)
                             (and, in the same transaction, creates the reservation's `vms`
                             rows and queues a `deploy` job)
  4. run the pending jobs, oldest first, through the runner (B-22)
  5. sweep orphans (B-73): destroy every daolab-r<id>-* VM whose reservation is terminal or
     gone and has no cleanup / reconcile job waiting, and release `leased` addresses still
     held by terminal reservations. Catches residue from crashes and manual runs.
  6. evaluate the health rules of every `active` reservation (B-67), store the verdict as its
     latest snapshot, and fire DAOLAB_WEBHOOK_URL when it flips to `down` (only then, not on
     every tick that stays down). Runs only with the telemetry stack switched on
     (DAOLAB_OTEL_ENDPOINT set); without it health falls back to the probe job (plan/09 §13).

A setup is freed by step 4 (cleanup verified clean -> released), after step 3 has already
looked at it, so the next booking on that setup starts on the NEXT tick. That costs at most
one DAOLAB_ENGINE_INTERVAL_SEC and is covered by the lead time the scheduler reserves before
every booking (plan/09 §6).

The engine keeps nothing in memory between ticks: every decision comes from the database and
the clock. Every state change is a compare-and-set (`models.transition_reservation`,
`models.transition_job`), so a second engine process can never double-fire a transition.
Runner calls block; ticks are serialised, so a long deploy simply delays the next tick.

Tracing (B-62): with DAOLAB_OTEL_ENDPOINT set, every job runs inside its own span. The span's
trace id is stored on the job (retries and the automatic cleanup of a failed deploy inherit it,
so one booking's whole story is one trace), every recorded step becomes a child span, and the
runner can hand `otel.traceparent()` to Ansible as TRACEPARENT. Off by default; no-op then.

Crash recovery (B-26): every tick starts by putting `running` jobs that have shown no activity
for DAOLAB_JOB_TIMEOUT_SEC (default 30 min) back to `pending`. Each step a runner records counts
as activity, so a slow but healthy job is not touched; a job whose engine died stops reporting
and is replayed (playbooks are idempotent). The timeout must be longer than the longest silent
stretch of a healthy job.

Single-flight per setup (B-24): a deploy, cleanup or reconcile job is only started if no other
such job is `running` on the same setup. The check and the pending -> running move happen in one
BEGIN IMMEDIATE transaction, so two engine processes cannot both win. A job that has to wait is
simply left `pending` and tried again next tick; it is not failed. Jobs on the same setup in one
tick run one after the other. Health probes are read-only and exempt. A job left `running` by a
crashed engine blocks its setup until crash recovery (B-26) puts it back.

What a finished job does to its reservation:
  * deploy ok      -> ready (first deploy), and the DPU's hw_class is recorded (plan/01
                      invariant 6); a redeploy of a `ready`/`active` slot leaves it as it was
  * deploy failed  -> retried as a fresh deploy job (attempt + 1) until DAOLAB_MAX_RETRIES
                      observed failures (B-25); once exhausted -> failed, with the job error as
                      failure_reason, plus an automatic `cleanup` job to tear down whatever the
                      partial deploy left behind (plan/09 §10)
  * deploy job on a `ready`/`active` reservation is a REDEPLOY (POST .../redeploy, B-28): the
                      runner replays the deploy, the job records the outcome, and the
                      reservation keeps its state either way (no retries, no automatic cleanup):
                      a failed replay must not tear down a lab the user is still working in;
                      they can redeploy again or clean up.
  * cleanup        -> B-71: cleanup, then verify_clean regardless of the cleanup result
                      (plan/09 §9); while residue remains, reconcile + verify again, up to
                      DAOLAB_RECONCILE_ATTEMPTS times. Clean: the IP leases are released and
                      the reservation goes `released` (from `cleaning` or `failed`); if that
                      was the setup's last dirty reservation, a quarantined setup is available
                      again. Residue: the reservation's leased IPs are quarantined, the setup
                      is flagged `quarantined` (a `maintenance` flag is left alone), and the
                      reservation goes `quarantined` (from `cleaning`; a `failed` one stays
                      `failed`, there is no edge).
  * reconcile      -> reconcile then verify_clean, once (force-clean, B-74, queues these):
                      clean -> every lease of the reservation is released (quarantined ones
                      too), the reservation goes `released`, and the setup is available again
                      if nothing else on it is dirty; residue -> the job fails and the setup
                      stays (or goes back to) quarantined.
  * health_probe   -> only the job is recorded

Snapshot-enabled setups (B-109c; setups.snapshot_enabled = 1, design v1.1 §6 "End of slot -
save"): a cleanup job first runs the save (service/snapshots.py: revoke + capture through
snapshot_capture.yml, the sealed file and key.age and hdr.json on the controller, `saved`
COMMITTED), then the cleanup, then the GATED wipe (home_wipe.yml; only when the DB row is `saved`
or the capture found the home equal to skel; otherwise it is not even started), then verify_clean
with the home check (`home:lab` while the home is kept) and the reconcile loop, then the
retention prune (3 unheld saved per user and setup), then the usual finish. A reconcile job
(force-clean) runs the same save first, so a failed capture is retried on the same row (D-7-4),
and a saved one is wiped again. No owner key, save_snapshot = 0, or any capture failure: no wipe,
the home is kept, `home:lab` is reported and the setup is quarantined. Every tick also fails the
`capturing` rows no running job works on (after crash recovery). With snapshot_enabled = 0 none
of this runs: the cleanup and reconcile jobs are exactly as above.

Restore (B-110; design v1.1 §6 "Restore", errata E-5/E-6, DDL v4.1 §4.1-§4.4): a `restore` job
(jobs.snapshot_id set; the API writes the ticket first, B-108b) runs only while its reservation
is `active` and only for the reservation's OWNER. In order: the checks (the setup is
snapshot-enabled; the snapshot is the owner's, on this setup, `saved`, unheld, with its three
files and a strict hdr.json; the runner can stage and reach the DPU), the swap check, then the
ticket is taken with the wall clock at that moment (its 5-minute TTL runs from the API's write,
so it is taken before the slow copy) and S checked against hdr.json's s_recipient, then the
staging (snapshot_stage.yml: ciphertext only), a `restore_started` step, and the DPU script over
dputransport with S on its stdin. restored: the profile replay below, then audited. refused: the
job fails, the home was not touched, no residue. partial or a transport failure: residue
restore_incomplete:<public_id> and the SETUP is quarantined (not the slot's leased IPs, which its
VMs still use; the end-of-slot cleanup releases them as usual). A job crash recovery replays after
`restore_started` is restore_incomplete without contacting the DPU again. The snapshot row is
never written.

Device profile (B-111b; design v1.1 §6 restore step 4, Q-REPLAY): the save of a snapshot-enabled
setup also records hdr.json's `profile` (or null). After `restored`, when it is not null, the
engine first decides whether the replay may run. Another use case than the booking's
(usecase_differs), or no owner's sign-off (DAOLAB_ALLOW_DESTRUCTIVE off: replay_not_allowed): it is
skipped, the playbook is not started, and the job succeeds, because nothing on the board was
touched. Otherwise it records a `replay_started` step and runs profile_replay.yml BEFORE the job
is finished. applied (or skipped by the script's own use case check): the job succeeds. A replay
that ran with any other result (refused, partial, a failed run, a missing or invalid report) is
restore_incomplete as above; the home stays restored. `replay_started` comes after
`restore_started`, so a crash during the replay follows the same rule. Every snapshot_restore audit
row has the result as `replay`. Its `reason` is replay:<code> when the replay was skipped or went
wrong, and `replayed` (as above) after a crash.

Tripwire (B-112b-2; design v1.1 §3): every verify_clean above, in all four cleanup / reconcile
paths, is followed by the tripwire check when the DPU's recorded hw_class has a baseline in
DAOLAB_TRIPWIRE_DIR (none: skipped, counted in TickResult.tripwire_skipped, logged; everything
else as before). Its findings, tripwire:<class>:<count>, are residue like any other, so they go
through the same reconcile loop and quarantine, and a later clean run frees the setup. A check
that gives no result (bad baseline, staging, transport or output) is not clean: "tripwire: could
not verify (<fixed code>)". The finished job's audit row records the hw_class and baseline
version of the check.
A two-admin tripwire_accept or tripwire_rebaseline approval (target = the hw_class) changes
nothing by itself. The engine, not an approvals hook (those run in the API process), executes it
in the first check after the approval that gave a result while verify_clean was clean, and that
check uses it up whether or not it matches (else a stale one would block the class: the one-open
index). The finding it covers is the newest one recorded before the request (audit ids order the
two). It must be the SAME reservation's, with the same baseline version: only counts are stored,
so without that an accept could hide another user's leftover. accept drops the items with exactly
the class and count, once. rebaseline needs every item to match, collects the board again, checks
that it differs from the baseline by exactly those counts, writes version N+1 (N is kept) and
checks the board against it. A production baseline is refused.

Controller steps (X-WIRE-1): after the pending jobs (step 4; B-112b-2's approvals are executed
inside them) and before the orphan sweep, every tick removes expired restore tickets
(tickets.sweep, count logged) and executes the due lost-key resets (keys.execute_due_resets: key
revoked, every snapshot of it deleted, files then row). The ticket sweep uses the wall clock at
that moment, like the ticket take: by then the tick's `now` may be many minutes old, and a ticket
written during the jobs would look like one from the future and be removed. Each step logs its
own failure (a fixed message and the error class) and never stops the tick. At start, unsafe swap
is refused, but only when a setup has snapshot_enabled = 1 (Q-SWAP).

X-WIRE-2 adds two steps after the resets (which now delete through B-108a's
snapshot_holds.delete_snapshot). The due snapshots (snapshot_holds.due_deletions) are deleted in
one transaction, each row in its own savepoint, so a row that fails is logged and rolled back and
the others go on. Failed rows are skipped: B-109c reuses them on a retry (D-7-4). Then the due home_discard approvals
(two admins, 24 h hold, DDL §3.6): while the setup is busy (a reservation queued to cleaning or
quarantined, a pending or running job, or the setup not `available`) the approval waits.
Otherwise home_wipe.yml (daolab_wipe_allowed true) and verify_clean with the home check run for
that setup only, with a setup context (reservation_id 0, no VMs, leases or access password).
Only when both succeed is the approval marked executed (the execution CAS) and audited; a
failure is logged and the next tick tries again. An approval cancelled while its wipe ran is
not executed, and the audit says so.
"""
import argparse
import json
import logging
import os
import re
import sqlite3
import signal
import stat
import sys
import time
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from . import agecli, config, health, hostcheck, ipam, keys, migrations, models, otel
from . import runner as runner_mod, scheduler, snapshot_holds, snapshots, tickets, tripwire
from .runner import RunResult

log = logging.getLogger("daolab.engine")

# The reservation state a job of each kind needs when it starts. If the reservation moved on
# (cancelled, admin override...) the job fails without calling the runner. A `deploy` job is
# either a first deploy (reservation `provisioning`, from `_start_due`) or a redeploy of a live
# slot (`ready`/`active`, from `POST /reservations/{id}/redeploy`, plan/09 §4).
EXPECTED_STATES = {
    "deploy": ("provisioning", "ready", "active"),     # ready/active = redeploy
    "cleanup": ("cleaning", "failed"),
    "health_probe": ("ready", "active"),
    "reconcile": ("quarantined", "failed"),           # failed: residue after a failed deploy
    "restore": ("active",),                           # B-110: the owner's live slot only
}


@dataclass
class TickResult:
    activated: int = 0       # ready -> active
    expired: int = 0         # active -> cleaning (cleanup job queued)
    started: int = 0         # queued -> provisioning (deploy job queued)
    recovered: int = 0       # stale running jobs put back to pending (B-26)
    jobs_run: int = 0
    deferred: int = 0        # pending jobs left waiting because their setup is busy (B-24)
    retried: int = 0         # deploy failure -> fresh deploy job queued (B-25)
    ready: int = 0           # deploy ok
    redeployed: int = 0      # redeploy ok (reservation unchanged)
    failed: int = 0          # deploy failed for the last time
    released: int = 0        # cleanup verified clean
    quarantined: int = 0     # residue after cleanup (and reconcile attempts)
    reconciled: int = 0      # reconcile job verified clean -> released (B-71/B-72)
    orphan_vms: int = 0      # VMs of terminal / unknown reservations destroyed (B-73)
    orphan_leases: int = 0   # leased addresses of terminal reservations released (B-73)
    health_checked: int = 0  # active reservations whose health was evaluated (B-67)
    went_down: int = 0       # ... of which flipped to `down` (webhook fired)
    tripwire_skipped: int = 0  # tripwire checks skipped: no baseline for the DPU (B-112b-2)

    @property
    def total(self) -> int:
        return (self.recovered + self.activated + self.expired + self.started + self.jobs_run
                + self.orphan_vms + self.orphan_leases)


def _ts(now: datetime) -> str:
    return models.format_ts(now)


class _Skip(Exception):
    """Abandon a transaction quietly: the situation changed under us."""


@contextmanager
def _txn(db: sqlite3.Connection):
    """BEGIN IMMEDIATE ... COMMIT, rolled back if the body raises (the error propagates)."""
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException as e:
        try:
            setattr(e, "_daolab_in_txn", True)
        except Exception:
            pass
        db.execute("ROLLBACK")
        raise
    try:
        db.execute("COMMIT")
    except BaseException as e:
        try:
            setattr(e, "_daolab_in_txn", True)
        except Exception:
            pass
        raise


# ---- 0. crash recovery -------------------------------------------------------------

def _recover_stale_jobs(db: sqlite3.Connection, now: datetime, timeout_sec: float) -> int:
    """Requeue `running` jobs with no activity for `timeout_sec` (B-26)."""
    if timeout_sec <= 0:
        raise ValueError(f"DAOLAB_JOB_TIMEOUT_SEC must be > 0, got {timeout_sec}")
    idle_before = models.format_ts(now - timedelta(seconds=timeout_sec))
    ids = models.requeue_stale_jobs(db, idle_before)   # each requeue is one atomic UPDATE
    for jid in ids:
        log.warning("job %s had no activity for %ss; back to pending", jid, timeout_sec)
    return len(ids)


# ---- 1. ready -> active -----------------------------------------------------------

def _promote_ready_to_active(db: sqlite3.Connection, now: datetime) -> int:
    n = 0
    rows = db.execute("SELECT id FROM reservations WHERE state = 'ready' AND start_at <= ? "
                      "ORDER BY start_at, id", (_ts(now),)).fetchall()
    for r in rows:
        try:
            models.transition_reservation(db, r["id"], "active", from_state="ready")
            n += 1
        except models.ReservationStateError:
            pass                                    # someone else moved it first
    return n


# ---- 2. active -> cleaning + cleanup job -----------------------------------------------

def _expire_active(db: sqlite3.Connection, now: datetime) -> int:
    n = 0
    rows = db.execute("SELECT id FROM reservations WHERE state = 'active' AND end_at <= ? "
                      "ORDER BY end_at, id", (_ts(now),)).fetchall()
    for r in rows:
        try:
            with _txn(db):
                models.transition_reservation(db, r["id"], "cleaning", from_state="active")
                models.create_job(db, r["id"], "cleanup")
            n += 1
        except models.ReservationStateError:
            pass                                    # someone else moved it first
    return n


# ---- 3. queued -> provisioning + deploy job -------------------------------------------

def _start_due(db: sqlite3.Connection, now: datetime, cfg: scheduler.SchedConfig) -> int:
    n = 0
    for r in scheduler.startable_queued(db):
        if models.held_by(db, r["setup_id"]) is not None:
            continue                                # the setup is still in use
        if models.unfinished_cleanup_job(db, r["setup_id"]) is not None:
            continue                                # B-94: its cleanup is outstanding
        uc = models.usecase_by_id(db, r["usecase_id"])
        lead = scheduler.start_lead_min(db, r["setup_id"], uc["hw_class"], cfg)
        if models.parse_ts(r["start_at"]).timestamp() - lead * 60 > now.timestamp():
            continue                                # not due yet
        try:
            with _txn(db):
                if models.held_by(db, r["setup_id"]) is not None:   # re-check under the lock
                    raise _Skip
                if models.unfinished_cleanup_job(db, r["setup_id"]) is not None:
                    raise _Skip
                if not scheduler.setup_available(db, r["setup_id"]):
                    raise _Skip
                models.transition_reservation(db, r["id"], "provisioning", from_state="queued")
                models.create_vms(db, r["id"])      # before any playbook: callbacks need them
                models.create_job(db, r["id"], "deploy")
            n += 1
        except (_Skip, models.ReservationStateError):
            pass
    return n


# ---- 4. run the pending jobs ----------------------------------------------------------

def _call(fn, ctx, sink, what: str) -> RunResult:
    """Run one runner function; a crash becomes a failed result instead of killing the tick."""
    try:
        return fn(ctx, sink)
    except Exception as e:                           # noqa: BLE001 — the engine must survive
        log.exception("runner %s crashed for reservation %s", what, ctx["id"])
        return RunResult(ok=False, error=f"{type(e).__name__}: {e}")


def _context(db, job, res) -> dict:
    """What the runner gets instead of a DB row: the reservation context (models) plus the job.
    B-109c: `snapshot_enabled: True` only for a snapshot-enabled setup (never a False key, so a
    flag-off context is exactly today's)."""
    ctx = {**models.reservation_context(db, res["id"]),
           "job_id": job["id"], "job_kind": job["kind"], "attempt": job["attempt"],
           "job_created_at": job["created_at"]}
    if _snapshot_enabled(db, res):
        ctx["snapshot_enabled"] = True
    return ctx


def _audit(db, job, action: str, detail: dict) -> None:
    models.audit(db, "engine", action, "reservation", job["reservation_id"],
                 {"job": job["id"], "attempt": job["attempt"], **detail},
                 trace_id=job["trace_id"])


def _move(db, res_id: int, new_state: str, **kw) -> bool:
    try:
        models.transition_reservation(db, res_id, new_state, **kw)
        return True
    except models.ReservationStateError as e:
        log.warning("not moving reservation %s to %s: %s", res_id, new_state, e)
        return False


def _finish(db, job_id: int, result: RunResult) -> None:
    if result.ok:
        models.transition_job(db, job_id, "succeeded")
    else:
        models.transition_job(db, job_id, "failed", error=result.error or "failed")


def _run_deploy(db, rn, job, res, ctx, sink, out: TickResult) -> RunResult:
    redeploy = res["state"] != "provisioning"          # ready/active: replay inside a live slot
    result = _call(rn.deploy, ctx, sink, "deploy")
    with _txn(db):          # job result + reservation move + audit commit together or not at all
        _finish(db, job["id"], result)
        if redeploy:
            if result.ok:
                out.redeployed += 1
            else:
                log.warning("redeploy of reservation %s failed: %s", res["id"], result.error)
        elif result.ok:
            uc = models.usecase_by_id(db, res["usecase_id"])
            if uc["hw_class"] is not None:
                models.set_dpu_hw_class(db, res["setup_id"], uc["hw_class"])
            if _move(db, res["id"], "ready", from_state="provisioning"):
                out.ready += 1
        elif job["attempt"] < config.settings.max_retries:
            # B-25: replay the deploy as a brand-new job; the reservation stays provisioning.
            # A later tick picks it up (pending_jobs was snapshotted before this row existed).
            models.create_job(db, res["id"], "deploy", attempt=job["attempt"] + 1,
                              trace_id=job["trace_id"])
            out.retried += 1
        else:
            if _move(db, res["id"], "failed", from_state="provisioning",
                     failure_reason=result.error or "deploy failed"):
                out.failed += 1
            models.create_job(db, res["id"], "cleanup", trace_id=job["trace_id"])
        _audit(db, job, "deploy", {"ok": result.ok, "error": result.error, "redeploy": redeploy})
    return result


def _is_clean(verified: RunResult) -> bool:
    return verified.ok and not verified.residue       # `ok` alone is not trusted


def _residue_result(verified: RunResult, after: str) -> RunResult:
    if _is_clean(verified):
        return RunResult(ok=True)
    what = ", ".join(verified.residue) if verified.residue else (verified.error or "unknown")
    return RunResult(ok=False, error=f"residue after {after}: {what}", residue=verified.residue)


def _quarantine_setup(db, res) -> None:
    """Residue survived: block the reservation's addresses and stop new deploys on the setup
    (B-18 gate). An admin's `maintenance` flag is stronger and is left alone."""
    ipam.quarantine_reservation(db, res["id"])
    setup = db.execute("SELECT availability FROM setups WHERE id = ?",
                       (res["setup_id"],)).fetchone()
    if setup["availability"] == "available":
        models.set_setup_availability(db, res["setup_id"], "quarantined")


def _maybe_free_setup(db, setup_id: int) -> None:
    """A quarantined setup is available again once none of its reservations is dirty."""
    setup = db.execute("SELECT availability FROM setups WHERE id = ?", (setup_id,)).fetchone()
    if setup["availability"] == "quarantined" and not models.dirty_reservations(db, setup_id):
        models.set_setup_availability(db, setup_id, "available")


# ---- B-112b-2: the tripwire after every verify_clean ------------------------------------------

TRIPWIRE_STEP = runner_mod.CHECK_FOR_KIND["tripwire"]


def _dpu_hw_class(db, setup_id: int) -> str | None:
    """What the DPU runs now (the row models.set_dpu_hw_class writes and the scheduler reads),
    not the use case's class."""
    row = db.execute("SELECT hw_class FROM resources WHERE setup_id = ? AND kind = 'dpu' "
                     "ORDER BY name LIMIT 1", (setup_id,)).fetchone()
    return row["hw_class"] if row else None


def _tripwire_code(e: Exception) -> str:
    """The fixed code of a failed check; never the exception's own text."""
    if isinstance(e, (tripwire.TripwireError, *_transport_errors())):
        return e.code
    log.error("tripwire run failed: %s", type(e).__name__)
    return "run_failed"


def _verify(db, rn, res, ctx, sink, out: TickResult, seen: dict) -> RunResult:
    """verify_clean, then the tripwire. `seen` is what the job's audit row gains: empty, or
    {"tripwire": {"hw_class", "baseline_version"}} when the last check gave a result."""
    seen.clear()
    verified = _call(rn.verify_clean, ctx, sink, "verify_clean")
    if not verified.ok and not verified.residue:
        return verified                              # could not verify: not clean already
    try:
        base = tripwire.read_baseline(config.settings.tripwire_dir,
                                      _dpu_hw_class(db, res["setup_id"]))
        if base is None:
            out.tripwire_skipped += 1
            log.warning("event=tripwire_skipped reason=no_baseline count=%d",
                        out.tripwire_skipped)
            return verified
        run = getattr(rn, "tripwire", None)
        if not callable(run):
            raise tripwire.TripwireError("no_runner")

        def check(b):
            return tripwire.check_items(*run(ctx, sink, mode="check", data=b.data))

        def collect(b):
            return run(ctx, sink, mode="collect", data=tripwire.collect_input(b.doc))

        found = left = check(base)
        if _is_clean(verified):
            base, left = _tripwire_approvals(db, res, base, found, check, collect)
    except Exception as e:                           # noqa: BLE001 — no result is never clean
        error = f"tripwire: could not verify ({_tripwire_code(e)})"
        sink(TRIPWIRE_STEP, "failed", error)
        return RunResult(ok=False, error=error, residue=verified.residue)
    seen["tripwire"] = {"hw_class": base.hw_class, "baseline_version": base.version}
    sink(TRIPWIRE_STEP, "failed" if left else "ok", "; ".join(left or found) or "tripwire:ok")
    if not left:
        return verified
    return RunResult(ok=False, error=verified.error or "residue found after cleanup",
                     residue=tuple(verified.residue) + tuple(left))


def _tripwire_finding(db, approval_id: int, hw_class: str):
    """(reservation id, baseline version, items) of the newest finding for this hw_class that
    was recorded before the approval was requested, or None. Both are audit rows, written in
    the same transaction as what they record, so their ids order them; no column is needed."""
    asked = db.execute("SELECT MIN(id) FROM audit_events WHERE action = 'approval_request' "
                       "AND object_type = 'approval' AND object_id = ?",
                       (approval_id,)).fetchone()[0]
    if asked is None:
        return None
    for row in db.execute("SELECT object_id, detail FROM audit_events WHERE id < ? "
                          "AND actor = 'engine' AND action IN ('cleanup', 'reconcile') "
                          "AND object_type = 'reservation' ORDER BY id DESC", (asked,)):
        detail = models.from_json(row["detail"])
        ran = detail.get("tripwire")
        items = [i for i in detail.get("residue") or ()
                 if runner_mod.parse_residue(i)[0] == "tripwire"]
        if ran and ran["hw_class"] == hw_class and items:
            return row["object_id"], ran["baseline_version"], items
    return None


def _tripwire_execute(db, approval, items, version: int, apply=None) -> bool:
    """Use up one approval (DDL §3.6's CAS) with its audit rows, and `apply` its effect in the
    same transaction: an effect that fails leaves the approval open. False if it was already
    used. Audit detail: class, count and baseline version only (design §3)."""
    now = models.utcnow()
    with _txn(db):
        cas = db.execute(
            """UPDATE admin_approvals SET executed_at = ?, updated_at = ?
               WHERE id = ? AND state = 'approved' AND executed_at IS NULL
                 AND (execute_after IS NULL OR execute_after <= ?)""",
            (now, now, approval["id"], now))
        if cas.rowcount != 1:
            return False
        for item in items or (None,):                # no effect: one row without a class
            cls, count = item.split(":")[1:] if item else (None, 0)
            models.audit(db, "engine", approval["action"], "approval", approval["id"],
                         {"class": cls, "count": int(count), "baseline_version": version})
        if apply is not None:
            apply()
    return True


def _tripwire_approvals(db, res, base, found, check, collect):
    """Execute the open approvals for this hw_class on a check that found `found`. Returns the
    baseline that now applies and the items that are left."""
    left = list(found)
    for approval in db.execute(
            """SELECT * FROM admin_approvals
               WHERE action IN ('tripwire_accept', 'tripwire_rebaseline') AND target_ref = ?
                 AND state = 'approved' AND executed_at IS NULL ORDER BY id""",
            (base.hw_class,)).fetchall():
        finding = _tripwire_finding(db, approval["id"], base.hw_class)
        same = finding is not None and finding[:2] == (res["id"], base.version)
        if approval["action"] == "tripwire_accept":
            matched = [i for i in found if same and i in finding[2]]
            if _tripwire_execute(db, approval, matched, base.version):
                left = [i for i in left if i not in matched]
            continue
        doc = _tripwire_next(base, found, collect) if same and found == finding[2] else None
        if doc is None:
            _tripwire_execute(db, approval, (), base.version)
            continue
        try:
            done = _tripwire_execute(db, approval, found, doc["version"],
                                     lambda: tripwire.write_next(base, doc))
        except tripwire.TripwireError as e:          # rolled back: the approval stays open
            log.error("event=tripwire_rebaseline status=failed code=%s", e.code)
            continue
        if done:
            base = tripwire.read_baseline(config.settings.tripwire_dir, base.hw_class)
            if base is None:
                raise tripwire.TripwireError("unreadable")
            return base, check(base)                 # any other approval waits for the next run
    return base, left


def _tripwire_next(base, found, collect) -> dict | None:
    """The next version of a synthetic baseline from a fresh collect, or None (refused) for a
    production baseline, a failed collect, or a board that no longer differs by `found`."""
    if base.kind != "synthetic":
        log.warning("event=tripwire_rebaseline status=refused code=production")
        return None
    try:
        doc = tripwire.build_baseline(tripwire.collect_text(*collect(base)), base.hw_class,
                                      base.version + 1, tripwire.ignore_of(base.doc))
    except Exception as e:                           # noqa: BLE001 — nothing is written
        log.warning("event=tripwire_rebaseline status=refused code=%s", _tripwire_code(e))
        return None
    if tripwire.diff_items(base.doc, doc) != found:
        log.warning("event=tripwire_rebaseline status=refused code=collect_differs")
        return None
    return doc


def _run_cleanup(db, rn, job, res, ctx, sink, out: TickResult) -> RunResult:
    if ctx.get("snapshot_enabled"):                     # B-109c; flag off: the code below, as is
        return _run_cleanup_snapshot(db, rn, job, res, ctx, sink, out)
    cleaned = _call(rn.cleanup, ctx, sink, "cleanup")
    seen: dict = {}                                  # B-112b-2: the tripwire's audit field
    verified = _verify(db, rn, res, ctx, sink, out, seen)          # whatever the cleanup said
    reconcile, attempts = getattr(rn, "reconcile", None), 0
    while not _is_clean(verified) and reconcile is not None \
            and attempts < config.settings.reconcile_attempts:
        attempts += 1                                # B-71: reconcile x N, verifying each time
        _call(reconcile, ctx, sink, "reconcile")
        verified = _verify(db, rn, res, ctx, sink, out, seen)
    result = _residue_result(verified, "cleanup")
    with _txn(db):          # job result + reservation move + audit commit together or not at all
        _finish(db, job["id"], result)
        if result.ok:
            ipam.release(db, res["id"])
            # from `cleaning` or from `failed` (the cleanup queued when retries ran out):
            # both have exactly one legal exit, this one.
            if _move(db, res["id"], "released", from_state=res["state"]):
                out.released += 1
            _maybe_free_setup(db, res["setup_id"])
        else:
            _quarantine_setup(db, res)
            # residue after an already-failed deploy has no reservation state to go to (no
            # failed -> quarantined edge); it stays `failed` and the setup carries the flag.
            if res["state"] == "cleaning" and _move(db, res["id"], "quarantined",
                                                    from_state="cleaning"):
                out.quarantined += 1
        _audit(db, job, "cleanup", {"ok": result.ok, "cleanup_ok": cleaned.ok,
                                    "reconcile_attempts": attempts,
                                    "residue": list(verified.residue), "error": result.error,
                                    **seen})
    return result


def _run_reconcile(db, rn, job, res, ctx, sink, out: TickResult) -> RunResult:
    if ctx.get("snapshot_enabled"):                     # B-109c; flag off: the code below, as is
        return _run_reconcile_snapshot(db, rn, job, res, ctx, sink, out)
    reconciled = _call(rn.reconcile, ctx, sink, "reconcile")
    seen: dict = {}                                  # B-112b-2: the tripwire's audit field
    verified = _verify(db, rn, res, ctx, sink, out, seen)
    result = _residue_result(verified, "reconcile")
    with _txn(db):
        _finish(db, job["id"], result)
        if result.ok:
            ipam.clear(db, res["id"])                 # quarantined addresses proven free too
            if _move(db, res["id"], "released", from_state=res["state"]):
                out.reconciled += 1
            _maybe_free_setup(db, res["setup_id"])
        else:
            _quarantine_setup(db, res)
        _audit(db, job, "reconcile", {"ok": result.ok, "reconcile_ok": reconciled.ok,
                                      "residue": list(verified.residue), "error": result.error,
                                      **seen})
    return result


# ---- B-109c: the end-of-slot save on snapshot-enabled setups ------------------------------

def _snapshot_enabled(db, res) -> bool:
    row = db.execute("SELECT snapshot_enabled FROM setups WHERE id = ?",
                     (res["setup_id"],)).fetchone()
    return row is not None and row["snapshot_enabled"] == 1


def _snapshot_root() -> str:
    return os.path.abspath(config.settings.snapshot_root)


def _snapshot_save(db, rn, job, res, ctx, sink) -> snapshots.Outcome:
    """Design §6 steps 2-5 (snapshots.save). Any Exception fails closed: no wipe follows."""
    try:
        return snapshots.save(db, rn, job, res, ctx, sink)
    except Exception as e:                           # noqa: BLE001 — keep the home
        log.error("snapshot save of reservation %s failed: %s", res["id"], type(e).__name__)
        return snapshots.Outcome("failed", "internal_error")


def _snapshot_wipe(db, rn, res, ctx, sink, saved: snapshots.Outcome) -> bool:
    """Step 7, the wipe gate, re-read from the DB. When the wipe is not allowed the playbook is
    not even started (home_wipe.yml's own gate is the second layer). True if the home was wiped."""
    wipe = getattr(rn, "wipe", None)
    try:
        allowed = snapshots.wipe_allowed(db, res, _snapshot_root(), saved)
    except Exception as e:                           # noqa: BLE001 — not proven: no wipe
        log.error("wipe gate of reservation %s failed: %s", res["id"], type(e).__name__)
        allowed = False
    if not allowed or not callable(wipe):
        return False
    return _call(lambda c, s: wipe(c, s, allowed=True), ctx, sink, "wipe").ok


def _snapshot_prune(db, res, saved: snapshots.Outcome) -> int:
    """Step 9: retention, after a save (before the finish, so a crash replays it)."""
    if saved.status != "saved":
        return 0
    root = _snapshot_root()
    try:
        return snapshots.prune_retention(db, res["user_id"], res["setup_id"],
                                         lambda conn, row: snapshots.delete_snapshot(conn, row, root))
    except Exception as e:                           # noqa: BLE001 — the next save prunes again
        log.error("retention prune for reservation %s failed: %s", res["id"], type(e).__name__)
        return 0


def _fail_stale_captures(db) -> None:
    """Every tick, after crash recovery: `capturing` rows no running job works on -> failed."""
    try:
        snapshots.fail_stale_captures(db, _snapshot_root())
    except Exception as e:                           # noqa: BLE001 — never stop the tick
        log.error("stale snapshot step failed: %s", type(e).__name__)


def _run_cleanup_snapshot(db, rn, job, res, ctx, sink, out: TickResult) -> RunResult:
    saved = _snapshot_save(db, rn, job, res, ctx, sink)              # revoke + capture + saved
    cleaned = _call(rn.cleanup, ctx, sink, "cleanup")               # apps cleanup + VMs
    wiped = _snapshot_wipe(db, rn, res, ctx, sink, saved)           # gated wipe
    seen: dict = {}                                  # B-112b-2: the tripwire's audit field
    verified = _verify(db, rn, res, ctx, sink, out, seen)           # with the home check
    reconcile, attempts = getattr(rn, "reconcile", None), 0
    while not _is_clean(verified) and reconcile is not None \
            and attempts < config.settings.reconcile_attempts:
        attempts += 1
        _call(reconcile, ctx, sink, "reconcile")
        verified = _verify(db, rn, res, ctx, sink, out, seen)
    _snapshot_prune(db, res, saved)
    result = _residue_result(verified, "cleanup")
    with _txn(db):
        _finish(db, job["id"], result)
        if result.ok:
            ipam.release(db, res["id"])
            if _move(db, res["id"], "released", from_state=res["state"]):
                out.released += 1
            _maybe_free_setup(db, res["setup_id"])
        else:
            _quarantine_setup(db, res)
            if res["state"] == "cleaning" and _move(db, res["id"], "quarantined",
                                                    from_state="cleaning"):
                out.quarantined += 1
        _audit(db, job, "cleanup", {"ok": result.ok, "cleanup_ok": cleaned.ok,
                                    "reconcile_attempts": attempts,
                                    "residue": list(verified.residue), "error": result.error,
                                    "snapshot": saved.status, "snapshot_reason": saved.reason,
                                    "wiped": wiped, **seen})
    return result


def _run_reconcile_snapshot(db, rn, job, res, ctx, sink, out: TickResult) -> RunResult:
    saved = _snapshot_save(db, rn, job, res, ctx, sink)              # D-7-4 retry, or the saved row
    reconciled = _call(rn.reconcile, ctx, sink, "reconcile")
    wiped = _snapshot_wipe(db, rn, res, ctx, sink, saved)
    seen: dict = {}                                  # B-112b-2: the tripwire's audit field
    verified = _verify(db, rn, res, ctx, sink, out, seen)
    _snapshot_prune(db, res, saved)
    result = _residue_result(verified, "reconcile")
    with _txn(db):
        _finish(db, job["id"], result)
        if result.ok:
            ipam.clear(db, res["id"])
            if _move(db, res["id"], "released", from_state=res["state"]):
                out.reconciled += 1
            _maybe_free_setup(db, res["setup_id"])
        else:
            _quarantine_setup(db, res)
        _audit(db, job, "reconcile", {"ok": result.ok, "reconcile_ok": reconciled.ok,
                                      "residue": list(verified.residue), "error": result.error,
                                      "snapshot": saved.status, "snapshot_reason": saved.reason,
                                      "wiped": wiped, **seen})
    return result


# ---- B-110: restore a saved snapshot into the owner's live home -------------------------------

RESTORE_STARTED = "restore_started"               # the step recorded just before the DPU run
REPLAY_STARTED = "replay_started"                 # ... and just before the profile replay
RESTORE_REPLAY_ENABLED = True                     # B-111b: replay hdr.json's profile, if any
TICKET_MOUNTINFO = tickets.DEFAULT_MOUNTINFO
DPU_RESTORE_DIR = runner_mod.DPU_RESTORE_DIR
DPU_RESTORE_SCRIPT = DPU_RESTORE_DIR + "/daolab-restore.py"
DPU_SKEL = "/etc/skel"
DPU_AGE = "/usr/local/bin/age"
_LOGIN_RE = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
_HEADER_KEYS = ["format", "compression", "public_id", "user_id", "setup", "hw_class", "usecase",
                "created_at", "raw_bytes", "age_sha256", "s_recipient", "profile"]


def _clock() -> datetime:
    """The wall clock at the moment of the ticket take or sweep (DECISION 1: the ticket's TTL runs
    from its file's mtime, so the tick's `now`, which may be minutes old, is not used)."""
    return datetime.now(timezone.utc)


class _RestoreFail(Exception):
    """A restore stops with this fixed code; nothing on the DPU needs undoing."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _restore_header(path: str, row, ctx) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            hdr = json.load(fh)
    except (OSError, ValueError):
        raise _RestoreFail("restore:bad_header") from None
    if not isinstance(hdr, dict) or list(hdr) != _HEADER_KEYS:
        raise _RestoreFail("restore:bad_header")
    if hdr["compression"] != "gzip":
        raise _RestoreFail("restore:bad_compression")
    ok = (hdr["format"] == snapshots.FORMAT and hdr["public_id"] == row["public_id"]
          and hdr["user_id"] == row["user_id"] and hdr["setup"] == ctx.get("setup")
          and isinstance(hdr["age_sha256"], str)
          and snapshots.SHA256_RE.fullmatch(hdr["age_sha256"]) is not None
          and isinstance(hdr["s_recipient"], str)
          and agecli.RECIPIENT_RE.fullmatch(hdr["s_recipient"]) is not None
          and (hdr["profile"] is None or snapshots.profile_ok(hdr["profile"])))
    if not ok:
        raise _RestoreFail("restore:bad_header")
    return hdr


def _restore_checks(db, rn, job, res, ctx):
    """Everything that can be refused before the ticket is taken (nothing has run yet).
    Returns (snapshot row, the three paths, hdr.json, the transport)."""
    if not _snapshot_enabled(db, res):                       # Q-3: never wiped afterwards
        raise _RestoreFail("restore:snapshots_off")
    row = None
    if job["snapshot_id"] is not None:
        row = db.execute("SELECT * FROM snapshots WHERE id = ?", (job["snapshot_id"],)).fetchone()
    if row is None:
        raise _RestoreFail("restore:no_snapshot")
    if row["user_id"] != res["user_id"]:                     # built from the reservation's owner
        raise _RestoreFail("restore:wrong_owner")
    if row["setup_id"] != res["setup_id"]:                   # Q-RESTORE: same setup
        raise _RestoreFail("restore:wrong_setup")
    if row["state"] != "saved":
        raise _RestoreFail("restore:not_saved")
    if row["delete_after"] is not None:                      # DDL v4.1 §4.3: no held rows
        raise _RestoreFail("restore:snapshot_held")
    paths = snapshots.paths(_snapshot_root(), row["user_id"], row["public_id"])
    for p in paths.values():
        try:
            if not stat.S_ISREG(os.lstat(p).st_mode):
                raise _RestoreFail("restore:files_missing")
        except OSError:
            raise _RestoreFail("restore:files_missing") from None
    hdr = _restore_header(paths["hdr"], row, ctx)
    if not _LOGIN_RE.fullmatch(str(ctx.get("access_login") or "")):
        raise _RestoreFail("restore:bad_login")
    timeout = int(config.settings.restore_timeout_sec)
    if not 0 < timeout < int(config.settings.job_timeout_sec):
        raise _RestoreFail("restore:bad_timeout")
    try:
        transport = rn.transport_for(ctx)
    except Exception:                                # noqa: BLE001 — no DPU to reach: stop
        raise _RestoreFail("restore:transport") from None
    if transport is None:
        raise _RestoreFail("restore:transport")
    return row, paths, hdr, transport


def _restore_audit(db, job, row_id, public_id, status, reason, files=0, replay="none") -> None:
    """`replay` (B-111b): none (no replay ran), applied, skipped, refused, partial, failed (the
    run), bad_report, or interrupted (a crash after `replay_started`)."""
    _audit(db, job, "snapshot_restore", {"snapshot_id": row_id, "public_id": public_id,
                                         "status": status, "reason": reason, "files": files,
                                         "replay": replay})


def _quarantine_setup_only(db, res) -> None:
    """B-110 (Q-5): a restore that did not finish blocks new deploys on the setup, like
    _quarantine_setup, but leaves the live slot's leased addresses alone: its VMs still use them
    and the end-of-slot cleanup releases them as usual. A `maintenance` flag is left alone."""
    setup = db.execute("SELECT availability FROM setups WHERE id = ?",
                       (res["setup_id"],)).fetchone()
    if setup["availability"] == "available":
        models.set_setup_availability(db, res["setup_id"], "quarantined")


def _restore_incomplete(db, job, res, row_id, public_id, reason, files=0,
                        replay="none") -> RunResult:
    result = RunResult(ok=False, residue=(runner_mod.residue_item("restore_incomplete",
                                                                  public_id),),
                       error=f"residue after restore: restore_incomplete:{public_id}")
    with _txn(db):
        _finish(db, job["id"], result)
        _quarantine_setup_only(db, res)
        _restore_audit(db, job, row_id, public_id, "partial", reason, files, replay)
    log.warning("event=restore_incomplete reservation=%s public_id=%s reason=%s",
                res["id"], public_id, reason)
    return result


def _restore_failed(db, job, code: str) -> RunResult:
    models.transition_job(db, job["id"], "failed", error=code)
    log.info("event=restore_failed job=%s code=%s", job["id"], code)
    return RunResult(ok=False, error=code)


def _unstage(rn, ctx, sink, public_id) -> None:
    """Best effort: remove the staged ciphertext (and script) after a staging or transport
    failure. The next staging also removes any leftover; a failure here changes nothing."""
    unstage = getattr(rn, "unstage", None)
    if callable(unstage):
        _call(lambda c, s: unstage(c, s, public_id=public_id), ctx, sink, "unstage")


def _replay_profile(rn, ctx, sink, public_id, profile) -> tuple[str, str]:
    """B-111b: put the recorded profile back. Returns the audit's replay status and a fixed
    reason; only `applied` and `skipped` are good. The two skips decided here start nothing;
    profile_replay.yml and its script check both again."""
    if profile["usecase"] != ctx["usecase"]:         # Q-REPLAY
        return "skipped", "usecase_differs"
    if not config.settings.allow_destructive:        # the owner's sign-off, as for the deploys
        return "skipped", "replay_not_allowed"
    sink(REPLAY_STARTED, "ok", public_id)            # also counts as job activity (B-26)
    replay = getattr(rn, "replay", None)
    if not callable(replay):
        return "failed", "no_runner"
    try:
        result, report = replay(ctx, sink, profile=profile)
    except Exception as e:                           # noqa: BLE001 — not proven: fail closed
        log.error("profile replay of reservation %s failed: %s", ctx["id"], type(e).__name__)
        return "failed", "run_failed"
    if report is None and not result.ok:
        return "failed", "run_failed"
    if not runner_mod.replay_report_ok(report):
        return "bad_report", "bad_report"
    if report["status"] in ("applied", "skipped") and not result.ok:
        return "failed", "run_failed"
    return report["status"], report["reason"]


def _run_restore(db, rn, job, res, ctx, sink) -> RunResult:
    job = models.job_by_id(db, job["id"])
    done = models.job_steps(job)
    started = [s for s in done if s["name"] == RESTORE_STARTED]
    if started:                                      # Q-2: a replay after the DPU run began
        public_id = started[-1].get("detail") or "unknown"
        cut = any(s["name"] == REPLAY_STARTED for s in done)
        return _restore_incomplete(db, job, res, job["snapshot_id"], public_id, "replayed",
                                   replay="interrupted" if cut else "none")
    try:
        row, paths, hdr, transport = _restore_checks(db, rn, job, res, ctx)
    except _RestoreFail as e:
        return _restore_failed(db, job, e.code)
    sid, pid = row["id"], row["public_id"]
    try:
        hostcheck.require_safe_swap()                # E-2: S is about to be in this process
    except hostcheck.HostCheckError:
        return _restore_failed(db, job, "restore:swap_unsafe")
    try:
        s = tickets.take(res["user_id"], pid, _clock(), mountinfo=TICKET_MOUNTINFO)
    except tickets.TicketError as e:
        return _restore_failed(db, job, str(e))
    try:
        try:
            if agecli.recipient_of(s) != hdr["s_recipient"]:
                return _restore_failed(db, job, "snapshot_key_mismatch")
        except Exception:                            # noqa: BLE001 — AgeError or worse: stop
            return _restore_failed(db, job, "restore:age_error")
        staged, report = None, None
        try:
            staged, report = rn.stage(ctx, sink, public_id=pid, src=paths["age"],
                                      age_sha256=hdr["age_sha256"])
        except Exception as e:                       # noqa: BLE001 — fail closed
            log.error("restore staging of reservation %s failed: %s", res["id"], type(e).__name__)
        if staged is None or not staged.ok:
            _unstage(rn, ctx, sink, pid)
            return _restore_failed(db, job, "restore:stage_failed")
        uid = report.get("owner_uid") if isinstance(report, dict) else None
        if (not isinstance(report, dict) or list(report) != ["staged", "owner_uid"]
                or report["staged"] is not True or not isinstance(uid, int)
                or isinstance(uid, bool) or not 0 <= uid <= 0xFFFFFFFE):
            _unstage(rn, ctx, sink, pid)
            return _restore_failed(db, job, "restore:bad_stage_report")
        args = ["--home", f"/home/{ctx['access_login']}", "--skel", DPU_SKEL,
                "--owner-uid", str(uid), "--ciphertext", f"{DPU_RESTORE_DIR}/{pid}.age",
                "--compression", hdr["compression"],
                "--cap-bytes", str(int(config.settings.snapshot_cap_bytes)), "--age", DPU_AGE]
        sink(RESTORE_STARTED, "ok", pid)             # the crash marker (Q-2), before the DPU run
        try:
            rc, out = transport.run_root(DPU_RESTORE_SCRIPT, args, stdin=s + b"\n",
                                         timeout=int(config.settings.restore_timeout_sec))
        except Exception as e:                       # noqa: BLE001 — unknown home state
            code = str(e) if isinstance(e, _transport_errors()) else "dputransport:exec"
            _unstage(rn, ctx, sink, pid)
            return _restore_incomplete(db, job, res, sid, pid, code)
    finally:
        del s                                        # Python can't zero memory; drop the reference
    status, reason, files = out["status"], out["reason"], out["files"]
    if status == "restored" and rc == 0:
        replay = "none"
        if RESTORE_REPLAY_ENABLED and hdr["profile"] is not None:   # before the job succeeds
            replay, why = _replay_profile(rn, ctx, sink, pid, hdr["profile"])
            if replay not in ("applied", "skipped"):
                return _restore_incomplete(db, job, res, sid, pid, f"replay:{why}", files, replay)
            if replay == "skipped":
                reason = f"replay:{why}"
        result = RunResult(ok=True)
        with _txn(db):
            _finish(db, job["id"], result)
            _restore_audit(db, job, sid, pid, "restored", reason, files, replay)
        return result
    if status == "refused" and rc != 0:              # the script left the home untouched
        code = f"restore_refused:{reason}"
        with _txn(db):
            models.transition_job(db, job["id"], "failed", error=code)
            _restore_audit(db, job, sid, pid, "refused", reason, 0)
        return RunResult(ok=False, error=code)
    return _restore_incomplete(db, job, res, sid, pid, reason, files)


def _transport_errors():
    from . import dputransport
    return (dputransport.TransportError,)


class _Busy(Exception):
    """The setup already has a running mutating job."""


def _claim(db: sqlite3.Connection, job) -> str:
    """Try to move `job` pending -> running. Returns "claimed", "busy" (single-flight: the
    setup has a running deploy/cleanup/reconcile job; the job stays pending) or "taken"
    (another engine got this job first). Check and move share one write transaction."""
    try:
        with _txn(db):
            fresh = models.job_by_id(db, job["id"])      # our snapshot may be stale
            if fresh is None or fresh["state"] != "pending":
                raise models.JobError(f"job {job['id']} is no longer pending")
            if job["kind"] in models.MUTATING_JOB_KINDS:
                res = models.reservation_by_id(db, job["reservation_id"])
                if models.running_mutating_job(db, res["setup_id"]) is not None:
                    raise _Busy
            models.transition_job(db, job["id"], "running")
    except _Busy:
        return "busy"
    except models.JobError:
        return "taken"
    return "claimed"


def _run_job(db, rn, job, out: TickResult) -> None:
    claim = _claim(db, job)
    if claim == "busy":
        out.deferred += 1
        log.info("job %s (%s) waits: its setup has a running job", job["id"], job["kind"])
        return
    if claim == "taken":
        return                                       # another engine took it
    out.jobs_run += 1
    try:
        res = models.reservation_by_id(db, job["reservation_id"])
        sink = runner_mod.job_sink(db, job["id"])
        expected = EXPECTED_STATES[job["kind"]]
        if res["state"] not in expected:
            models.transition_job(
                db, job["id"], "failed",
                error=f"reservation is {res['state']}, expected {' or '.join(expected)}")
            return
        try:
            fn = runner_mod.method_for(rn, job["kind"])
        except runner_mod.RunnerError as e:
            models.transition_job(db, job["id"], "failed", error=str(e))
            return
        ctx = _context(db, job, res)
        log_for = getattr(rn, "log_path_for", None)  # B-84: the ansible runner's job log
        if callable(log_for) and not job["log_path"]:
            models.set_job_log_path(db, job["id"], log_for(job["id"]))
        with otel.job_span(job, ctx) as span:        # B-62: one trace per job (no-op if off)
            if span is not None:
                if models.set_job_trace_id(db, job["id"], span.trace_id):
                    job = models.job_by_id(db, job["id"])  # retries / auto-cleanup inherit it
                sink = _traced(sink, span)
            if job["kind"] == "deploy":
                result = _run_deploy(db, rn, job, res, ctx, sink, out)
            elif job["kind"] == "cleanup":
                result = _run_cleanup(db, rn, job, res, ctx, sink, out)
            elif job["kind"] == "reconcile":
                result = _run_reconcile(db, rn, job, res, ctx, sink, out)
            elif job["kind"] == "restore":
                result = _run_restore(db, rn, job, res, ctx, sink)
            else:                                    # health_probe
                result = _call(fn, ctx, sink, job["kind"])
                _finish(db, job["id"], result)
            if span is not None:
                span.finish(result.ok, result.error)
    except Exception as e:                           # noqa: BLE001 — one job never stops the tick
        if getattr(e, "_daolab_in_txn", False):
            raise
        kind = job["kind"]
        mutating = kind in models.MUTATING_JOB_KINDS
        code = f"engine_error:{kind}" if mutating else f"engine_error:{type(e).__name__}"
        try:
            models.transition_job(db, job["id"], "failed", error=code)
        except models.JobError:
            log.error("job %s already moved; could not record %s", job["id"], code)
        else:
            log.error("job %s (%s) failed: %s", job["id"], kind, code)
        if mutating:
            try:
                crashed_res = models.reservation_by_id(db, job["reservation_id"])
                residue = f"engine_error:{kind}"
                action = "snapshot_restore" if kind == "restore" else kind
                with _txn(db):
                    if kind == "restore":
                        _quarantine_setup_only(db, crashed_res)
                    else:
                        _quarantine_setup(db, crashed_res)
                    if kind == "cleanup" and crashed_res["state"] == "cleaning" \
                            and _move(db, crashed_res["id"], "quarantined",
                                      from_state="cleaning"):
                        out.quarantined += 1
                    elif kind == "deploy" and crashed_res["state"] == "provisioning" \
                            and _move(db, crashed_res["id"], "failed",
                                      from_state="provisioning", failure_reason=code):
                        out.failed += 1
                    _audit(db, job, action,
                           {"ok": False, "error": code, "residue": [residue],
                            "engine_crash": True})
                log.warning("event=engine_crash job=%s kind=%s quarantined=1", job["id"], kind)
            except Exception:
                log.exception("job %s (%s) crashed; could not quarantine setup", job["id"], kind)


def _traced(sink, span):
    """Record each step on the job row and as a child span of the job's span."""
    def step(name: str, state: str = "ok", detail: str | None = None) -> None:
        sink(name, state, detail)
        span.step(name, state, detail)
    return step


# ---- 5. orphan sweep (B-73) ----------------------------------------------------------------

_TAGGED = re.compile(r"^daolab-r(\d+)-")


def _job_waiting(db, res_id: int) -> bool:
    """A pending or running job will deal with this reservation's leftovers itself."""
    return db.execute("SELECT 1 FROM jobs WHERE reservation_id = ? AND state IN "
                      "('pending', 'running') LIMIT 1", (res_id,)).fetchone() is not None


def _orphan(db, res_id: int) -> bool:
    res = models.reservation_by_id(db, res_id)
    if res is None:
        return True                                  # e.g. a VM made by hand or a dropped row
    return res["state"] in models.TERMINAL_STATES and not _job_waiting(db, res_id)


def _sweep_log_sink(name: str, state: str = "ok", detail: str | None = None) -> None:
    log.info("event=orphan_sweep step=%s state=%s detail=%s", name, state, detail)


def _sweep_orphans(db, rn, out: TickResult) -> None:
    models.wipe_access_passwords(db)                 # a finished slot's password is not kept
    lister, destroyer = getattr(rn, "tagged_vms", None), getattr(rn, "destroy_vms", None)
    left_behind: set[int] = set()                    # reservations whose VMs survived
    if lister is not None and destroyer is not None:
        try:
            rows = list(lister())
        except Exception:                            # noqa: BLE001 — never stop the tick
            log.exception("orphan sweep: could not list the testbed's VMs")
            rows = []
        # P-0c/P-0d: a strict name AND a strict XO id, or the VM is skipped (count logged). The name stays
        # here (it gives the reservation id); only the ids go to the runner.
        vms, bad_names, bad_ids = models.classify_tagged_vms(rows)
        if bad_names:
            log.warning("orphan sweep: skipped %d VM name(s) of an unexpected shape", bad_names)
        if bad_ids:
            log.warning("orphan sweep: skipped %d VM id(s) of an unexpected shape", bad_ids)
        doomed = [v for v in vms if _orphan(db, int(_TAGGED.match(v.name).group(1)))]
        if doomed:
            ids = [v.id for v in doomed]
            result = _call(lambda _ctx, sink: destroyer(ids, sink), {"id": 0},
                           _sweep_log_sink, "destroy_vms")
            if result.ok:
                out.orphan_vms += len(doomed)
            else:
                left_behind = {int(_TAGGED.match(v.name).group(1)) for v in doomed}
            models.audit(db, "engine", "orphan_sweep", None, None,
                         {"vms": [v.name for v in doomed], "vm_ids": ids,
                          "ok": result.ok, "error": result.error})
    rows = db.execute(
        f"""SELECT DISTINCT l.reservation_id FROM ip_leases l
            JOIN reservations r ON r.id = l.reservation_id
            WHERE l.state = 'leased' AND r.state IN ({", ".join("?" for _ in models.TERMINAL_STATES)})""",
        models.TERMINAL_STATES).fetchall()
    for r in rows:
        rid = r["reservation_id"]
        if rid in left_behind or _job_waiting(db, rid):
            continue
        n = ipam.release(db, rid)
        if n:
            out.orphan_leases += n
            models.audit(db, "engine", "orphan_sweep", "reservation", rid, {"leases_released": n})


# ---- 6. health of active reservations (B-67) ---------------------------------------------

def post_webhook(payload: dict) -> None:
    """POST `payload` to DAOLAB_WEBHOOK_URL, at most once: a failure is logged, never retried
    and never blocks the engine (plan/04 "Webhook on ready" semantics). No-op when unset."""
    url = (config.settings.webhook_url or "").strip()
    if not url:
        return
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            log.info("event=webhook r=%s status=%s", payload.get("reservation_id"), resp.status)
    except Exception as e:                           # noqa: BLE001 — at-most-once by design
        log.warning("event=webhook r=%s failed: %s", payload.get("reservation_id"), e)


def _health_query():
    """The Prometheus query function, or None when the telemetry stack is off."""
    if not (config.settings.otel_endpoint or "").strip():
        return None
    return health.prometheus(config.settings.prometheus_url)


def _evaluate_health(db, now: datetime, query, out: TickResult) -> None:
    rows = db.execute("SELECT * FROM reservations WHERE state = 'active' ORDER BY id").fetchall()
    for r in rows:
        try:
            verdict = health.verdict_object(health.evaluate_reservation(db, r["id"], now, query))
        except Exception:                            # noqa: BLE001 — one bad rule set must not stop the tick
            log.exception("health evaluation failed for reservation %s", r["id"])
            continue
        with _txn(db):
            prev = models.save_health_snapshot(db, r["id"], verdict)
        out.health_checked += 1
        if verdict["verdict"] == "down" and prev != "down":
            out.went_down += 1
            ctx = models.reservation_context(db, r["id"])
            post_webhook({"event": "reservation.health_down", "reservation_id": r["id"],
                          "usecase": ctx["usecase"], "setup": ctx["setup"], "user": ctx["user"],
                          "previous": prev, "health": verdict})


def _run_pending(db, rn, out: TickResult) -> None:
    for job in models.pending_jobs(db):
        _run_job(db, rn, job, out)


# ---- controller steps: ticket sweep and due key resets (X-WIRE-1) ----------------------

def _sweep_tickets() -> None:
    """Every tick: expired restore tickets go. tickets.sweep logs the count itself."""
    try:
        tickets.sweep(_clock(), mountinfo=TICKET_MOUNTINFO)
    except Exception as e:                           # noqa: BLE001 — never stop the tick
        log.error("ticket sweep step failed: %s", type(e).__name__)


def _execute_due_resets(db, now: datetime) -> None:
    """Every tick: approved lost-key resets whose hold is over. keys.execute_due_resets opens its
    own transaction and rolls it back on a failure, so the next tick tries again. Each snapshot
    goes through B-108a's snapshot_holds.delete_snapshot (X-WIRE-2: it reads snapshot_root itself
    and otherwise does exactly what snapshots.delete_snapshot did)."""
    try:
        n = keys.execute_due_resets(db, _ts(now), snapshot_holds.delete_snapshot)
        if n:
            log.info("event=key_resets executed=%d", n)
    except Exception as e:                           # noqa: BLE001 — never stop the tick
        log.error("key reset step failed: %s", type(e).__name__)


# ---- controller steps: due snapshot deletions and home discards (X-WIRE-2) ----------------

def _delete_due_snapshots(db, now: datetime) -> None:
    """Every tick: the snapshots snapshot_holds.due_deletions returns go: files, then the row,
    then the audit (snapshot_holds.delete_snapshot). The rows are read under the write lock, so an
    owner's cancel can't slip in between; each row has its own savepoint, so one that fails is
    rolled back and logged and the others go on."""
    deleted = failed = 0
    try:
        with _txn(db):
            for row in snapshot_holds.due_deletions(db, _ts(now)):
                db.execute("SAVEPOINT xwire2_delete")
                try:
                    snapshot_holds.delete_snapshot(db, row)
                except Exception as e:               # noqa: BLE001 — one row never stops the rest
                    db.execute("ROLLBACK TO xwire2_delete")
                    db.execute("RELEASE xwire2_delete")
                    failed += 1
                    log.error("snapshot delete failed: %s", type(e).__name__)
                    continue
                db.execute("RELEASE xwire2_delete")
                deleted += 1
    except Exception as e:                           # noqa: BLE001 — never stop the tick
        log.error("snapshot deletion step failed: %s", type(e).__name__)
        return
    if deleted or failed:
        log.info("event=snapshot_deletions deleted=%d failed=%d", deleted, failed)


_DISCARD_DUE = """SELECT * FROM admin_approvals
    WHERE action = 'home_discard' AND state = 'approved' AND executed_at IS NULL
      AND execute_after IS NOT NULL AND execute_after <= ?"""
# the reservation states that keep a home discard waiting: live, or residue an admin must see
_DISCARD_WAIT_STATES = ("queued", "provisioning", "ready", "active", "cleaning", "quarantined")


class _DiscardFailed(Exception):
    """A home discard that can't go ahead this tick; `code` is a fixed word, safe to log."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _due_home_discards(db, now_s: str) -> list:
    return db.execute(_DISCARD_DUE + " ORDER BY id", (now_s,)).fetchall()


def _still_due(db, approval_id: int, now_s: str) -> bool:
    return db.execute(_DISCARD_DUE + " AND id = ?", (now_s, approval_id)).fetchone() is not None


def _discard_setup(db, target_ref: str):
    prefix = "setup:"
    return models.setup_by_name(db, target_ref[len(prefix):]) if target_ref.startswith(prefix) \
        else None


def _setup_busy(db, setup) -> bool:
    """Wait while anything else may use or inspect the setup: not `available` (quarantined or
    maintenance), a reservation queued to cleaning or quarantined, or any pending or running job
    on one of its reservations (e.g. the reconcile of a failed one)."""
    if setup["availability"] != "available":
        return True
    marks = ", ".join("?" for _ in _DISCARD_WAIT_STATES)
    return db.execute(
        f"""SELECT 1 FROM reservations r WHERE r.setup_id = ? AND (r.state IN ({marks})
                OR EXISTS (SELECT 1 FROM jobs j WHERE j.reservation_id = r.id
                           AND j.state IN ('pending', 'running')))
            LIMIT 1""", (setup["id"], *_DISCARD_WAIT_STATES)).fetchone() is not None


def _setup_context(db, setup) -> dict:
    """What the runner gets for a home discard: the setup alone. reservation_id 0 is the form
    tasks/resolve.yml documents for a run that belongs to no reservation; no VMs, leases or
    access password. `snapshot_enabled` makes verify_clean run its home check."""
    return {"id": 0, "reservation_id": 0, "setup": setup["name"], "usecase": None, "user": None,
            "diy": False, "templates": {}, "roles": {}, "verify": {}, "vms": [], "leases": [],
            "members": [{"name": m["name"], "kind": m["kind"], "host": m["host"]}
                        for m in models.setup_members(db, setup["id"])],
            "snapshot_enabled": True}


def _discard_sink(name: str, state: str = "ok", detail: str | None = None) -> None:
    log.info("event=home_discard step=%s state=%s", name, state)      # never the detail text


def _discard_home(db, rn, approval, now: datetime) -> None:
    """One due home_discard: wait, or wipe + verify + execute. Raises _DiscardFailed."""
    aid, now_s = approval["id"], _ts(now)
    setup = _discard_setup(db, approval["target_ref"])
    if setup is None:
        raise _DiscardFailed("unknown_setup")
    if _setup_busy(db, setup):
        log.debug("event=home_discard approval=%d status=waiting", aid)
        return
    ctx = _setup_context(db, setup)
    if not any(m["kind"] == "dpu" for m in ctx["members"]):
        raise _DiscardFailed("no_dpu")               # the playbooks would do nothing and "pass"
    if not _still_due(db, aid, now_s):               # a slow discard before it: read it again
        return
    try:
        wiped = rn.wipe(ctx, _discard_sink, allowed=True)
    except Exception as e:                           # noqa: BLE001 — the class only, no text
        raise _DiscardFailed(type(e).__name__) from None
    if not wiped.ok:
        raise _DiscardFailed("wipe_failed")
    try:
        verified = rn.verify_clean(ctx, _discard_sink)
    except Exception as e:                           # noqa: BLE001
        raise _DiscardFailed(type(e).__name__) from None
    if not verified.ok:
        raise _DiscardFailed("not_clean")
    with _txn(db):
        cas = db.execute(
            """UPDATE admin_approvals SET executed_at = ?, updated_at = ?
               WHERE id = ? AND action = 'home_discard' AND state = 'approved'
                 AND executed_at IS NULL AND execute_after IS NOT NULL AND execute_after <= ?""",
            (now_s, now_s, aid, now_s))
        status = "executed" if cas.rowcount == 1 else "approval_changed"
        models.audit(db, "engine", "home_discard_execute", "approval", aid,
                     {"approval_id": aid, "setup_id": setup["id"], "status": status})
    if status == "executed":
        log.info("event=home_discard approval=%d status=executed", aid)
    else:
        log.warning("home discard: approval=%d changed while the home was wiped", aid)


def _discard_homes(db, rn, now: datetime) -> None:
    """Every tick: the due home_discard approvals, one by one; one that fails is logged with a
    fixed code, stays unexecuted (the next tick tries again) and never stops the others."""
    try:
        due = _due_home_discards(db, _ts(now))
    except Exception as e:                           # noqa: BLE001 — never stop the tick
        log.error("home discard step failed: %s", type(e).__name__)
        return
    for approval in due:
        try:
            _discard_home(db, rn, approval, now)
        except _DiscardFailed as e:
            log.error("home discard failed: approval=%d code=%s", approval["id"], e.code)
        except Exception as e:                       # noqa: BLE001
            log.error("home discard failed: approval=%d code=%s", approval["id"],
                      type(e).__name__)


# ---- the tick + entry point ----------------------------------------------------------

def tick(db: sqlite3.Connection, now: datetime, rn=None,
         cfg: scheduler.SchedConfig | None = None,
         job_timeout_sec: float | None = None, health_query=None) -> TickResult:
    """One pass. `now` is injected (tests freeze it); `rn` defaults to the configured runner;
    `health_query` (a health.Query) defaults to Prometheus when the telemetry stack is on."""
    rn = rn if rn is not None else runner_mod.get_runner()
    cfg = cfg if cfg is not None else scheduler.SchedConfig.from_settings(config.settings)
    if job_timeout_sec is None:
        job_timeout_sec = config.settings.job_timeout_sec
    out = TickResult()
    out.recovered = _recover_stale_jobs(db, now, job_timeout_sec)
    _fail_stale_captures(db)                         # B-109c: after recovery, before the jobs
    out.activated = _promote_ready_to_active(db, now)
    out.expired = _expire_active(db, now)
    out.started = _start_due(db, now, cfg)
    _run_pending(db, rn, out)
    _sweep_tickets()                                 # X-WIRE-1: these two after the jobs
    _execute_due_resets(db, now)
    _delete_due_snapshots(db, now)                   # X-WIRE-2: then these two
    _discard_homes(db, rn, now)
    _sweep_orphans(db, rn, out)
    query = health_query if health_query is not None else _health_query()
    if query is not None:
        _evaluate_health(db, now, query, out)
    return out


def run_loop(db, interval_sec: float, rn=None, sleep=time.sleep, max_ticks: int | None = None,
             clock=lambda: datetime.now(timezone.utc)) -> int:
    """Tick forever (or `max_ticks` times). A crash inside one tick is logged and the loop
    carries on — the engine is stateless, so the next tick starts from the database."""
    ticks = 0
    while max_ticks is None or ticks < max_ticks:
        try:
            result = tick(db, clock(), rn)
            if result.total:
                log.info("tick: %s", result)
        except Exception:                            # noqa: BLE001
            log.exception("tick failed")
        ticks += 1
        if max_ticks is not None and ticks >= max_ticks:
            break
        sleep(interval_sec)
    return ticks


def stop_on_sigterm() -> None:
    """SIGTERM (systemctl stop) ends the loop like ^C does. A job cut off mid-playbook stays
    `running` and crash recovery takes it on the next start, as after a kill."""
    signal.signal(signal.SIGTERM, signal.default_int_handler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m service.engine",
                                     description="Run one engine tick, or tick forever with --loop.")
    parser.add_argument("--loop", action="store_true",
                        help="tick every DAOLAB_ENGINE_INTERVAL_SEC seconds until interrupted")
    opts = parser.parse_args(argv)
    logging.basicConfig(level=getattr(logging, config.settings.log_level.upper(), logging.INFO))
    otel.setup_tracing(None, "daolab-engine")       # B-61/B-62: no-op without an endpoint
    db = models.connect(config.settings.db_path)
    have, want = migrations.current_version(db), migrations.latest_version()
    if have != want:
        print(f"error: database schema is v{have} but this checkout expects v{want}; "
              "run `daolab init` first", file=sys.stderr)
        return 1
    try:
        migrations.refuse_reverted_schema(db)    # a reverted v13 DB passes the check above
    except migrations.RevertedSchema as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    try:
        if hostcheck.snapshots_in_use(db):           # Q-SWAP: never checked with snapshots off
            hostcheck.require_safe_swap()
    except hostcheck.HostCheckError as e:            # a fixed message
        print(f"error: {e}", file=sys.stderr)
        return 1
    if config.settings.job_timeout_sec <= 0:
        print(f"error: DAOLAB_JOB_TIMEOUT_SEC must be > 0, got {config.settings.job_timeout_sec}",
              file=sys.stderr)
        return 1
    try:
        rn = runner_mod.get_runner()
    except runner_mod.RunnerError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    try:
        if not opts.loop:
            result = tick(db, datetime.now(timezone.utc), rn)
            print(f"tick done: {result}")
            return 0
        stop_on_sigterm()
        try:
            run_loop(db, config.settings.engine_interval_sec, rn)
        except KeyboardInterrupt:
            print("engine stopped")
        return 0
    finally:
        _close_runner(rn)


def _close_runner(rn) -> None:
    """Give the runner a chance to tidy up when the engine process ends. The mock runner (B-68)
    keeps a fake telemetry exporter per reservation and removes its Prometheus target file on
    `close()`; without this a stopped engine would leave targets pointing at dead ports."""
    close = getattr(rn, "close", None)
    if callable(close):
        try:
            close()
        except Exception:                            # noqa: BLE001 — never hide the real exit
            log.exception("runner close failed")


if __name__ == "__main__":
    sys.exit(main())
