"""X-WIRE-2: the engine tick runs B-108a's snapshot deletions and the home discards.

After X-WIRE-1's two steps (ticket sweep, due lost-key resets) and before the orphan sweep, each
tick now:

  * deletes the due snapshots: snapshot_holds.due_deletions(conn, now), then
    snapshot_holds.delete_snapshot(conn, row) for each (files, then the row, then the audit).
    A `failed` row is skipped (Option C, Q7): B-109c keeps it so the reservation's retry reuses
    it (D-7-4); when failed rows go is for Rama to decide. One failing row is logged with a fixed
    message and never stops the others or the tick;
  * executes the due home_discard approvals: while the setup is busy it waits; when it is free
    the engine runs home_wipe.yml (daolab_wipe_allowed True) and verify_clean with the home check
    for that setup only, and marks the approval executed (execution CAS + audit) only when both
    succeeded. A failure leaves it unexecuted: the next tick tries again.

The lost-key resets now delete through snapshot_holds.delete_snapshot (same two arguments).
tests/conftest.py points the ticket dir at tmp_path for every test.

Frozen clock, the mock runner, files under tmp_path only. No secret, S or nonce is involved.
"""
import dataclasses
import logging
import os
import sqlite3
from datetime import timedelta

import pytest

from service import config, engine, keys, models, snapshot_holds, snapshots, tickets
from service.runner import MockRunner, RunResult
from service.scheduler import SchedConfig
from tests.conftest import NOW, T, mk_res, mk_setup, mk_usecase, mk_user
from tests.test_engine_wiring import Reset, no_names
from tests.test_snapshots import World, files_under, saved_row

CREATED = "2026-08-30T08:00:00Z"
DUE = models.format_ts(NOW)                              # due exactly at the tick's `now`
NOT_DUE = models.format_ts(NOW + timedelta(seconds=1))
NEXT_DAY = models.format_ts(NOW + timedelta(days=1))
WAIT_STATES = ("queued", "provisioning", "ready", "active", "cleaning", "quarantined")


@pytest.fixture
def settings(tmp_path, monkeypatch):
    tdir = tmp_path / "tickets"
    tdir.mkdir(mode=0o700)
    os.chmod(tdir, 0o700)
    s = dataclasses.replace(config.settings, ticket_dir=str(tdir), runner="mock",
                            snapshot_root=str(tmp_path / "snaps"), mock_step_sec=0.0,
                            mock_fail="", db_path=str(tmp_path / "e.db"))
    monkeypatch.setattr(config, "settings", s)
    mi = tmp_path / "mountinfo"
    mi.write_text(f"30 1 0:40 / {tmp_path} rw,nosuid - tmpfs tmpfs rw\n")
    monkeypatch.setattr(engine, "TICKET_MOUNTINFO", str(mi))
    monkeypatch.setattr(engine, "_clock", lambda: NOW)
    return s


@pytest.fixture
def orphans(monkeypatch):
    """The orphan sweep is replaced by a counter: it shows the tick went on after our steps."""
    ran = []
    monkeypatch.setattr(engine, "_sweep_orphans", lambda *a: ran.append(1))
    return ran


def tick(db, rn=None, now=NOW):
    return engine.tick(db, now, rn or MockRunner(step_sec=0.0), SchedConfig())


def audits(db, action):
    return [models.from_json(a["detail"]) for a in reversed(models.list_audit_events(db, 500))
            if a["action"] == action]


def snap_ids(db):
    return [r["id"] for r in db.execute("SELECT id FROM snapshots ORDER BY id")]


# ---- 1. due snapshot deletions ----------------------------------------------------------------

class Snaps:
    """alice's reservation on `tb` and her snapshots:
      due      saved, own hold due exactly now          -> deleted
      failed   failed, no hold, reservation retryable   -> kept (D-7-4 retry)
      later    saved, own hold not due yet              -> kept
      kept     saved, no hold                           -> kept
      held     saved, delete_after due but held by an approval (its reset is due tomorrow)
                                                        -> kept"""

    def __init__(self, db, s):
        self.db, self.root = db, s.snapshot_root
        self.w = World(db, self.root, state="cleaning")
        mk = lambda day, **k: saved_row(self.w, f"2026-08-0{day}T00:00:00Z", **k)  # noqa: E731
        self.due, self.failed, self.later, self.kept, self.held = (
            mk(1), mk(2, state="failed"), mk(3), mk(4), mk(5))
        self._hold(self.due[0], DUE)
        self._hold(self.later[0], NOT_DUE)
        # failed row stays attached to a retryable reservation (D-7-4).
        db.execute("UPDATE snapshots SET reservation_id=? WHERE id=?", (self.w.rid, self.failed[0]))
        second = mk_user(db, "second-admin", "admin")[0]
        self.aid = db.execute(
            """INSERT INTO admin_approvals (action, target_ref, requested_by, decided_by,
                   decided_at, state, execute_after, created_at, updated_at)
               VALUES ('lost_key_reset', ?, ?, ?, ?, 'approved', ?, ?, ?)""",
            (f"key:{self.w.key_id}", self.w.admin, second, CREATED, NEXT_DAY,
             CREATED, CREATED)).lastrowid
        self._hold(self.held[0], DUE, self.aid)

    def _hold(self, sid, delete_after, approval_id=None):
        self.db.execute("""UPDATE snapshots SET delete_after = ?, delete_requested_by = ?,
                           hold_approval_id = ? WHERE id = ?""",
                        (delete_after, self.w.uid, approval_id, sid))

    def files_of(self, pair):
        return [os.path.basename(p) for p in snapshots.paths(self.root, self.w.uid, pair[1]).values()
                if os.path.exists(p)]

    def pids(self):
        return [p for _s, p in (self.due, self.failed, self.later, self.kept, self.held)]


def test_a_due_own_hold_is_deleted_files_then_row_and_audited(db, settings, orphans, caplog):
    caplog.set_level(logging.DEBUG)
    s = Snaps(db, settings)
    tick(db)
    assert snap_ids(db) == [s.failed[0], s.later[0], s.kept[0], s.held[0]]
    assert s.files_of(s.due) == []
    assert len(files_under(s.w.udir())) == 12                 # 4 kept rows x 3 files
    done = audits(db, "snapshot_delete")
    assert [(d["snapshot_id"], d["state"]) for d in done] == [(s.due[0], "saved")]
    assert "event=snapshot_deletions deleted=1 failed=0" in caplog.text
    assert no_names(caplog.text, *s.pids(), s.root)
    assert orphans == [1]
    caplog.clear()
    tick(db)                                                  # nothing left that is due
    assert len(audits(db, "snapshot_delete")) == 1
    assert "event=snapshot_deletions" not in caplog.text


def test_a_failed_row_is_kept_for_its_retry(db, settings):
    """A failed row stays while its reservation is retryable (not released, no pending/running job)."""
    s = Snaps(db, settings)
    for later in (0, 1, 23):                                  # before the key's reset (24 h)
        tick(db, now=NOW + timedelta(hours=later))
    assert s.failed[0] in snap_ids(db)
    assert db.execute("SELECT state FROM snapshots WHERE id = ?",
                      (s.failed[0],)).fetchone()[0] == "failed"
    assert s.failed[0] not in [d["snapshot_id"] for d in audits(db, "snapshot_delete")]
    # once the reservation is released and no job waits, the row is deleted
    db.execute("UPDATE reservations SET state='released' WHERE id=?", (s.w.rid,))
    tick(db, now=NOW + timedelta(hours=23))
    assert s.failed[0] not in snap_ids(db)


def test_the_files_go_before_the_row(db, settings, monkeypatch):
    s = Snaps(db, settings)
    seen = []
    real = snapshots.delete_snapshot_files

    def files_first(root, user_id, public_id):
        seen.append((public_id, db.execute("SELECT COUNT(*) FROM snapshots WHERE public_id = ?",
                                           (public_id,)).fetchone()[0]))
        assert root == os.path.abspath(settings.snapshot_root)
        return real(root, user_id, public_id)

    monkeypatch.setattr(snapshots, "delete_snapshot_files", files_first)
    tick(db)
    assert seen == [(s.due[1], 1)]


def test_an_approval_held_row_is_not_deleted_even_when_its_delete_after_is_due(db, settings):
    s = Snaps(db, settings)
    tick(db, now=NOW + timedelta(hours=1))                    # the own hold of `later` is due too
    assert snap_ids(db) == [s.failed[0], s.kept[0], s.held[0]]
    assert len(s.files_of(s.held)) == 3


def test_one_failing_row_does_not_stop_the_others_or_the_tick(db, settings, orphans, caplog):
    caplog.set_level(logging.DEBUG)
    s = Snaps(db, settings)
    stuck = snapshots.paths(s.root, s.w.uid, s.due[1])["age"]
    os.unlink(stuck)
    os.mkdir(stuck)                                           # unlink of a directory fails
    hour = NOW + timedelta(hours=1)                           # `later` is due too
    tick(db, now=hour)
    assert snap_ids(db) == [s.due[0], s.failed[0], s.kept[0], s.held[0]]
    assert s.files_of(s.later) == []
    assert [d["snapshot_id"] for d in audits(db, "snapshot_delete")] == [s.later[0]]
    assert "snapshot delete failed: IsADirectoryError" in caplog.text
    assert "event=snapshot_deletions deleted=1 failed=1" in caplog.text
    assert no_names(caplog.text, *s.pids(), s.root, "Traceback")
    assert orphans == [1] and not db.in_transaction
    os.rmdir(stuck)
    tick(db, now=hour)                                        # the files already gone are fine
    assert snap_ids(db) == [s.failed[0], s.kept[0], s.held[0]]


def test_a_row_whose_hold_was_cleared_before_the_tick_is_kept(db, settings):
    s = Snaps(db, settings)
    snapshot_holds.clear_own_hold(db, db.execute("SELECT * FROM snapshots WHERE id = ?",
                                                 (s.due[0],)).fetchone(), DUE)
    tick(db)
    assert s.due[0] in snap_ids(db) and len(s.files_of(s.due)) == 3


def test_a_failing_deletion_step_is_logged_and_the_tick_goes_on(db, settings, orphans,
                                                              monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    r = Reset(db, settings, DUE)

    def boom(conn, now):
        raise sqlite3.OperationalError(f"no such file {settings.snapshot_root}")

    monkeypatch.setattr(snapshot_holds, "due_deletions", boom)
    tick(db)
    assert "snapshot deletion step failed: OperationalError" in caplog.text
    assert no_names(caplog.text, settings.snapshot_root)
    assert r.key_state() == "revoked" and orphans == [1] and not db.in_transaction


# ---- 2. the resets delete through snapshot_holds.delete_snapshot -------------------------------

def test_resets_and_due_deletions_use_snapshot_holds_delete_snapshot(db, settings, monkeypatch):
    r = Reset(db, settings, DUE)
    bob_due = r.bob_sid
    db.execute("UPDATE snapshots SET delete_after = ?, delete_requested_by = ? WHERE id = ?",
               (DUE, r.bob, bob_due))
    calls = []
    real = snapshot_holds.delete_snapshot

    def spy(conn, row, *extra):
        assert extra == ()                                    # the two-argument shape
        calls.append(row["id"])
        return real(conn, row)

    def old(*a, **k):
        raise AssertionError("snapshots.delete_snapshot must not be called by the tick")

    monkeypatch.setattr(snapshot_holds, "delete_snapshot", spy)
    monkeypatch.setattr(snapshots, "delete_snapshot", old)
    reset_rows = sorted(r.rows())
    tick(db)
    assert calls == reset_rows + [bob_due]                    # the reset first, then the sweep
    assert r.rows() == [] and r.files() == [] and r.key_state() == "revoked"


# ---- 3. home discards ---------------------------------------------------------------------------

class Spy(MockRunner):
    """The mock runner, recording what the discard asked of it (setup, context) and able to fail
    the wipe or the verify, or to run `during_wipe` while the wipe runs."""

    def __init__(self):
        super().__init__(step_sec=0.0)
        self.calls, self.contexts = [], []
        self.fail_wipe = self.fail_verify = False
        self.crash = None
        self.during_wipe = None

    def _home(self, res):
        return res.get("reservation_id") == 0

    def wipe(self, res, step, *, allowed):
        if self._home(res):
            self.calls.append(("wipe", res["setup"], allowed))
            self.contexts.append(dict(res))
            if self.crash:
                raise self.crash
            if self.during_wipe:
                self.during_wipe()
            if self.fail_wipe:
                step("wipe_home", "failed", "home wipe refused: remove_failed")
                return RunResult(ok=False, error="home wipe refused: remove_failed")
        return super().wipe(res, step, allowed=allowed)

    def verify_clean(self, res, step):
        if self._home(res):
            self.calls.append(("verify", res["setup"], res.get("snapshot_enabled")))
            if self.fail_verify:
                return RunResult(ok=False, error="residue found after cleanup",
                                 residue=("home:lab",))
        return super().verify_clean(res, step)


class Discard:
    """Setups tb-01 and tb-02 (each with a DPU) and a use case; `approve` adds an approved
    home_discard whose hold ends at `execute_after`."""

    def __init__(self, db):
        self.db = db
        self.s1 = mk_setup(db, "tb-01", ["wire"], dpu_hw_class="c")
        self.s2 = mk_setup(db, "tb-02", ["wire"], dpu_hw_class="c")
        self.uc = mk_usecase(db, "uc", ["wire"], hw_class="c")
        self.a1 = mk_user(db, "admin-1", "admin")[0]
        self.a2 = mk_user(db, "admin-2", "admin")[0]

    def approve(self, setup="tb-01", execute_after=DUE, state="approved"):
        decided = state != "pending"
        return self.db.execute(
            """INSERT INTO admin_approvals (action, target_ref, requested_by, decided_by,
                   decided_at, state, execute_after, created_at, updated_at)
               VALUES ('home_discard', ?, ?, ?, ?, ?, ?, ?, ?)""",
            (f"setup:{setup}", self.a1, self.a2 if decided else None,
             CREATED if decided else None, state, execute_after if decided else None,
             CREATED, CREATED)).lastrowid

    def approval(self, aid):
        return self.db.execute("SELECT * FROM admin_approvals WHERE id = ?", (aid,)).fetchone()


@pytest.fixture
def frozen_states(monkeypatch):
    """The tick's state moves are switched off, so a reservation keeps the state a test gave it
    (the discard step sees exactly that state)."""
    for name in ("_promote_ready_to_active", "_expire_active", "_start_due"):
        monkeypatch.setattr(engine, name, lambda *a, **k: 0)
    monkeypatch.setattr(engine, "_run_pending", lambda *a, **k: None)


def test_a_due_discard_on_a_free_setup_wipes_verifies_and_is_executed(db, settings, orphans,
                                                                    caplog):
    caplog.set_level(logging.DEBUG)
    d = Discard(db)
    aid = d.approve()
    rn = Spy()
    tick(db, rn)
    assert rn.calls == [("wipe", "tb-01", True), ("verify", "tb-01", True)]
    row = d.approval(aid)
    assert (row["state"], row["executed_at"]) == ("approved", DUE)
    assert audits(db, "home_discard_execute") == [
        {"approval_id": aid, "setup_id": d.s1, "status": "executed"}]
    assert f"event=home_discard approval={aid} status=executed" in caplog.text
    assert orphans == [1]
    tick(db, rn)                                              # used up
    assert len(rn.calls) == 2 and len(audits(db, "home_discard_execute")) == 1


def test_the_discard_audit_action_is_a_listed_audit_action(db, settings):
    d = Discard(db)
    d.approve()
    tick(db, Spy())
    written = {a["action"] for a in models.list_audit_events(db, 500)}
    assert "home_discard_execute" in written
    assert "home_discard_execute" in models.AUDIT_ACTIONS
    assert written <= set(models.AUDIT_ACTIONS)


def test_the_discard_context_is_the_setup_only(db, settings):
    d = Discard(db)
    d.approve()
    rid = mk_res(db, d.s1, d.uc, T(5), T(6), state="released")   # an old booking: not used
    rn = Spy()
    tick(db, rn)
    ctx = rn.contexts[0]
    assert (ctx["id"], ctx["reservation_id"], ctx["setup"]) == (0, 0, "tb-01")
    assert ctx["snapshot_enabled"] is True                     # verify_clean runs the home check
    assert sorted(m["name"] for m in ctx["members"]) == ["tb-01-dpu", "tb-01-tg"]
    assert ctx["vms"] == [] and ctx["leases"] == []
    assert not ctx.get("access_password") and "job_id" not in ctx
    assert rid not in rn.wiped


@pytest.mark.parametrize("state", WAIT_STATES)
def test_a_discard_waits_while_the_setup_has_a_live_reservation(db, settings, frozen_states,
                                                                state, caplog):
    caplog.set_level(logging.DEBUG)
    d = Discard(db)
    aid = d.approve()
    rid = mk_res(db, d.s1, d.uc, T(8), T(10), state=state)
    rn = Spy()
    tick(db, rn)
    tick(db, rn)
    assert rn.calls == [] and d.approval(aid)["executed_at"] is None
    assert audits(db, "home_discard_execute") == []
    db.execute("UPDATE reservations SET state = 'released' WHERE id = ?", (rid,))
    tick(db, rn)
    assert [c[0] for c in rn.calls] == ["wipe", "verify"]
    assert d.approval(aid)["executed_at"] == DUE


@pytest.mark.parametrize("busy", ["pending_job", "running_job", "quarantined", "maintenance"])
def test_a_discard_waits_while_the_setup_is_being_worked_on_or_not_available(
        db, settings, frozen_states, busy):
    d = Discard(db)
    aid = d.approve()
    rid = mk_res(db, d.s1, d.uc, T(5), T(6), state="failed")
    if busy.endswith("_job"):
        jid = models.create_job(db, rid, "reconcile")
        db.execute("UPDATE jobs SET state = ? WHERE id = ?", (busy.split("_")[0], jid))
    else:
        models.set_setup_availability(db, d.s1, busy)
    rn = Spy()
    tick(db, rn)
    assert rn.calls == [] and d.approval(aid)["executed_at"] is None


def test_a_discard_that_is_not_due_or_not_approved_does_nothing(db, settings):
    d = Discard(db)
    later = d.approve(execute_after=NOT_DUE)
    d.approve(setup="tb-02", state="pending")
    d.approve(setup="tb-02", state="rejected", execute_after=None)
    d.approve(setup="tb-02", state="cancelled")                # its hold would be due
    rn = Spy()
    tick(db, rn)
    assert rn.calls == []
    tick(db, rn, now=NOW + timedelta(seconds=1))               # tb-01's hold is over
    assert rn.calls == [("wipe", "tb-01", True), ("verify", "tb-01", True)]
    assert d.approval(later)["executed_at"] == NOT_DUE


def test_a_failed_wipe_is_not_executed_and_is_retried(db, settings, orphans, caplog):
    caplog.set_level(logging.DEBUG)
    d = Discard(db)
    aid = d.approve()
    rn = Spy()
    rn.fail_wipe = True
    tick(db, rn)
    assert rn.calls == [("wipe", "tb-01", True)]               # no verify after a failed wipe
    assert d.approval(aid)["executed_at"] is None and audits(db, "home_discard_execute") == []
    assert f"home discard failed: approval={aid} code=wipe_failed" in caplog.text
    assert "remove_failed" not in caplog.text                  # the runner's text is not logged
    assert orphans == [1]
    rn.fail_wipe = False
    tick(db, rn)
    assert d.approval(aid)["executed_at"] == DUE


def test_a_failed_verify_is_not_executed_and_is_retried(db, settings, caplog):
    caplog.set_level(logging.DEBUG)
    d = Discard(db)
    aid = d.approve()
    rn = Spy()
    rn.fail_verify = True
    tick(db, rn)
    tick(db, rn)
    assert [c[0] for c in rn.calls] == ["wipe", "verify"] * 2
    assert d.approval(aid)["executed_at"] is None and audits(db, "home_discard_execute") == []
    assert f"home discard failed: approval={aid} code=not_clean" in caplog.text
    rn.fail_verify = False
    tick(db, rn)
    assert d.approval(aid)["executed_at"] == DUE


def test_a_runner_crash_is_logged_with_its_class_only_and_the_tick_goes_on(db, settings, orphans,
                                                                         caplog):
    caplog.set_level(logging.DEBUG)
    d = Discard(db)
    aid = d.approve()
    rn = Spy()
    rn.crash = RuntimeError(f"cannot open {settings.snapshot_root}/x")
    tick(db, rn)
    assert d.approval(aid)["executed_at"] is None
    assert f"home discard failed: approval={aid} code=RuntimeError" in caplog.text
    assert no_names(caplog.text, settings.snapshot_root, "Traceback")
    assert orphans == [1] and not db.in_transaction


def test_a_discard_never_touches_another_setup(db, settings, frozen_states):
    d = Discard(db)
    a1 = d.approve("tb-01")
    a2 = d.approve("tb-02")
    mk_res(db, d.s2, d.uc, T(8), T(10), state="active")        # tb-02 is in use
    rn = Spy()
    tick(db, rn)
    assert rn.calls == [("wipe", "tb-01", True), ("verify", "tb-01", True)]
    assert all(m["name"].startswith("tb-01-") for c in rn.contexts for m in c["members"])
    assert d.approval(a1)["executed_at"] == DUE and d.approval(a2)["executed_at"] is None


def test_one_failing_discard_does_not_stop_the_next(db, settings):
    d = Discard(db)
    a1 = d.approve("tb-01")
    a2 = d.approve("tb-02")
    rn = Spy()
    real_wipe = rn.wipe

    def wipe(res, step, *, allowed):
        if res["setup"] == "tb-01" and res.get("reservation_id") == 0:
            raise OSError(5, "I/O error")
        return real_wipe(res, step, allowed=allowed)

    rn.wipe = wipe
    tick(db, rn)
    assert d.approval(a1)["executed_at"] is None and d.approval(a2)["executed_at"] == DUE


def test_a_discard_cancelled_while_the_wipe_ran_is_not_executed_and_is_audited(db, settings,
                                                                             caplog):
    caplog.set_level(logging.DEBUG)
    d = Discard(db)
    aid = d.approve()
    rn = Spy()
    rn.during_wipe = lambda: db.execute(
        "UPDATE admin_approvals SET state = 'cancelled' WHERE id = ?", (aid,))
    tick(db, rn)
    row = d.approval(aid)
    assert (row["state"], row["executed_at"]) == ("cancelled", None)
    assert audits(db, "home_discard_execute") == [
        {"approval_id": aid, "setup_id": d.s1, "status": "approval_changed"}]
    assert f"home discard: approval={aid} changed while the home was wiped" in caplog.text


def test_a_discard_cancelled_before_the_wipe_is_never_run(db, settings, monkeypatch):
    """A slow discard earlier in the same tick: the next one is read again before its wipe."""
    d = Discard(db)
    a1 = d.approve("tb-01")
    a2 = d.approve("tb-02")
    rn = Spy()
    real_wipe = rn.wipe

    def wipe(res, step, *, allowed):
        if res["setup"] == "tb-01":
            db.execute("UPDATE admin_approvals SET state = 'cancelled' WHERE id = ?", (a2,))
        return real_wipe(res, step, allowed=allowed)

    rn.wipe = wipe
    tick(db, rn)
    assert [c[1] for c in rn.calls] == ["tb-01", "tb-01"]
    assert d.approval(a1)["executed_at"] == DUE and d.approval(a2)["state"] == "cancelled"


def test_a_setup_without_a_dpu_or_an_unknown_setup_is_never_executed(db, settings, caplog):
    caplog.set_level(logging.DEBUG)
    d = Discard(db)
    mk_setup(db, "tb-nodpu", ["wire"], has_dpu=False)
    a1 = d.approve("tb-nodpu")
    a2 = d.approve("tb-gone")
    rn = Spy()
    tick(db, rn)
    assert rn.calls == []
    assert d.approval(a1)["executed_at"] is None and d.approval(a2)["executed_at"] is None
    assert f"home discard failed: approval={a1} code=no_dpu" in caplog.text
    assert f"home discard failed: approval={a2} code=unknown_setup" in caplog.text


def test_the_new_steps_run_after_the_resets_and_before_the_orphans(db, settings, monkeypatch):
    order = []

    def record(target, attr, name, result=0):
        monkeypatch.setattr(target, attr, lambda *a, **k: order.append(name) or result)

    record(engine, "_run_pending", "jobs")
    record(tickets, "sweep", "ticket_sweep")
    record(keys, "execute_due_resets", "key_resets")
    record(snapshot_holds, "due_deletions", "deletions", [])
    record(engine, "_due_home_discards", "home_discards", [])
    record(engine, "_sweep_orphans", "orphans")
    tick(db)
    assert order == ["jobs", "ticket_sweep", "key_resets", "deletions", "home_discards",
                     "orphans"]


# ---- 4. the conftest ticket dir -----------------------------------------------------------------

def test_every_test_gets_a_ticket_dir_under_its_tmp_path(tmp_path):
    root = str(tmp_path) + os.sep
    assert config.settings.ticket_dir.startswith(root)
    assert os.environ["DAOLAB_TICKET_DIR"] == config.settings.ticket_dir
    assert config.Settings.from_env().ticket_dir == config.settings.ticket_dir
    assert not os.path.exists(config.settings.ticket_dir)     # not created: a sweep finds none


# ---- parity: no snapshot rows, no approvals -> the tick is as before ---------------------------

def _slot_ends(monkeypatch, stubbed):
    """One ended slot on a setup without snapshots, ticked twice. Returns the results, the DB dump
    and the runner's calls. `stubbed`: the two X-WIRE-2 steps do nothing, as before."""
    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    rn = Spy()
    with monkeypatch.context() as m:
        m.setattr(models, "utcnow", lambda: models.format_ts(NOW))
        if stubbed:
            m.setattr(snapshot_holds, "due_deletions", lambda *a, **k: [])
            m.setattr(engine, "_due_home_discards", lambda *a, **k: [], raising=False)
        models.init_db(conn)
        mk_user(conn, "u1")
        sid = mk_setup(conn, "tb", ["wire"], dpu_hw_class="c")
        uc = mk_usecase(conn, "uc", ["wire"], hw_class="c")
        rid = mk_res(conn, sid, uc, T(7), T(9), state="active")
        results = [tick(conn, rn), tick(conn, rn)]
        assert models.reservation_by_id(conn, rid)["state"] == "released"
    dump = "\n".join(conn.iterdump())
    conn.close()
    return results, dump, rn.calls


def test_parity_without_snapshot_rows_or_approvals_the_tick_is_as_before(settings, monkeypatch,
                                                                       caplog):
    caplog.set_level(logging.DEBUG)
    wired = _slot_ends(monkeypatch, False)
    assert "event=snapshot_deletions" not in caplog.text and "home discard" not in caplog.text
    before = _slot_ends(monkeypatch, True)
    assert wired == before
    assert wired[2] == []                                      # no wipe, no setup verify
