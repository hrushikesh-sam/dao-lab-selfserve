"""X-WIRE-1: the engine tick calls the merged controller functions, and the engine start checks swap.

After the pending jobs (so after crash recovery, the stale-capture step and B-112b-2's approval
execution, which runs inside the jobs) each tick runs two steps:

  * tickets.sweep, with the engine's wall clock at that moment (B-110's DECISION 1: a ticket's age
    comes from its mtime, and the tick's `now` may be many minutes old by then);
  * keys.execute_due_resets, with the tick's `now` and snapshots.delete_snapshot on snapshot_root.

Each step catches and logs its own failure with a fixed message. engine.main() refuses to start on
unsafe swap, but only when a setup has snapshot_enabled = 1 (Q-SWAP).

The real functions run here on files under tmp_path only; the ticket files hold no S.
"""
import dataclasses
import logging
import os
import sqlite3
from datetime import timedelta

import pytest

from service import config, engine, hostcheck, keys, models, runner, snapshots, tickets
from service.runner import MockRunner
from service.scheduler import SchedConfig
from tests.conftest import NOW, T, mk_res, mk_setup, mk_usecase, mk_user
from tests.test_snapshots import World, files_under, mk_key, saved_row

CREATED = "2026-08-30T08:00:00Z"
DUE = models.format_ts(NOW)                              # due exactly at the tick's `now`
NOT_DUE = models.format_ts(NOW + timedelta(seconds=1))
PUBLIC_ID = "c" * 32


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


def tick(db, now=NOW):
    return engine.tick(db, now, MockRunner(step_sec=0.0), SchedConfig())


def ticket(s, n, at):
    """A ticket-shaped file (no S in it) last written at `at`."""
    name = f"{n:032x}-1-{PUBLIC_ID}"
    path = os.path.join(s.ticket_dir, name)
    with open(path, "wb") as fh:
        fh.write(b"not a secret")
    os.chmod(path, 0o600)
    os.utime(path, (at.timestamp(), at.timestamp()))
    return name


class Reset:
    """alice's active key with four snapshots, one of them held by the reset's approval, and an
    approved lost_key_reset of that key. bob has his own key and one snapshot."""

    def __init__(self, db, s, execute_after):
        self.db, self.root = db, s.snapshot_root
        self.w = World(db, self.root, state="released")
        second = mk_user(db, "second-admin", "admin")[0]
        self.aid = db.execute(                           # models.insert would set created_at
            """INSERT INTO admin_approvals (action, target_ref, requested_by, decided_by,
                   decided_at, state, execute_after, created_at, updated_at)
               VALUES ('lost_key_reset', ?, ?, ?, ?, 'approved', ?, ?, ?)""",
            (f"key:{self.w.key_id}", self.w.admin, second, CREATED, execute_after,
             CREATED, CREATED)).lastrowid
        retryable = mk_res(db, self.w.sid, self.w.uc, T(10), T(11), state="cleaning",
                           user_id=self.w.uid)
        made = [saved_row(self.w, "2026-08-01T00:00:00Z"),
                saved_row(self.w, "2026-08-02T00:00:00Z"),
                saved_row(self.w, "2026-08-03T00:00:00Z", state="failed"),
                saved_row(self.w, "2026-08-04T00:00:00Z")]
        db.execute("UPDATE snapshots SET reservation_id = ? WHERE id = ?",
                   (retryable, made[2][0]))
        db.execute("""UPDATE snapshots SET delete_after = ?, delete_requested_by = ?,
                      hold_approval_id = ? WHERE id = ?""",
                   (execute_after, self.w.admin, self.aid, made[-1][0]))
        self.pids = [pid for _sid, pid in made]
        self.bob = mk_user(db, "bob")[0]
        self.bob_key = mk_key(db, self.bob, self.w.admin)
        self.bob_sid, self.bob_pid = saved_row(self.w, "2026-08-05T00:00:00Z", user_id=self.bob)

    def key_state(self, key_id=None):
        return self.db.execute("SELECT state FROM keys WHERE id = ?",
                               (key_id or self.w.key_id,)).fetchone()[0]

    def executed_at(self):
        return self.db.execute("SELECT executed_at FROM admin_approvals WHERE id = ?",
                               (self.aid,)).fetchone()[0]

    def rows(self):
        return [r["id"] for r in self.db.execute("SELECT id FROM snapshots WHERE key_id = ?",
                                                 (self.w.key_id,))]

    def files(self):
        return files_under(self.w.udir())

    def untouched(self):
        return (self.key_state() == "active" and self.executed_at() is None
                and len(self.rows()) == 4)


def no_names(text, *names):
    """Counts and fixed text only: none of these names or paths were logged."""
    return not [n for n in names if n in text]


# ---- the ticket sweep -------------------------------------------------------------------------

def test_every_tick_sweeps_the_tickets_and_logs_only_the_count(db, settings, caplog):
    caplog.set_level(logging.DEBUG)
    old = [ticket(settings, n, NOW - timedelta(seconds=tickets.TTL_SECONDS + 1)) for n in (1, 2)]
    fresh = ticket(settings, 3, NOW)
    tick(db)
    assert os.listdir(settings.ticket_dir) == [fresh]
    assert "ticket sweep: removed 2" in caplog.text
    caplog.clear()
    tick(db)
    assert os.listdir(settings.ticket_dir) == [fresh]
    assert "ticket sweep: removed 0" in caplog.text
    assert no_names(caplog.text, *old, fresh, PUBLIC_ID, settings.ticket_dir)


def test_the_sweep_gets_the_clock_of_that_moment_and_the_engines_mountinfo(db, settings,
                                                                         monkeypatch):
    calls = []
    later = NOW + timedelta(minutes=20)
    monkeypatch.setattr(engine, "_clock", lambda: later)
    monkeypatch.setattr(tickets, "sweep",
                        lambda now, mountinfo=None: calls.append((now, mountinfo)) or 0)
    tick(db)
    tick(db)
    assert calls == [(later, engine.TICKET_MOUNTINFO)] * 2


def test_a_ticket_written_while_a_long_job_ran_is_kept(db, settings, monkeypatch):
    """With the tick's `now` it would look 20 minutes in the future and be deleted."""
    clock = [NOW]
    monkeypatch.setattr(engine, "_clock", lambda: clock[0])
    expired = ticket(settings, 1, NOW - timedelta(seconds=tickets.TTL_SECONDS + 1))
    written = []

    def long_jobs(_db, _rn, _out):
        clock[0] = NOW + timedelta(minutes=20)
        written.append(ticket(settings, 2, clock[0]))

    monkeypatch.setattr(engine, "_run_pending", long_jobs)
    tick(db)
    left = os.listdir(settings.ticket_dir)
    assert expired not in left
    assert left == written


# ---- the due resets ---------------------------------------------------------------------------

def test_a_due_reset_revokes_the_key_and_deletes_every_snapshot_of_it(db, settings, caplog):
    caplog.set_level(logging.DEBUG)
    r = Reset(db, settings, DUE)
    assert len(r.files()) == 12
    tick(db)
    assert r.key_state() == "revoked"
    assert r.executed_at() == DUE                         # the tick's `now`, in the DB's format
    assert r.rows() == [] and r.files() == []
    assert r.key_state(r.bob_key) == "active"             # nobody else's
    assert db.execute("SELECT COUNT(*) FROM snapshots WHERE id = ?",
                      (r.bob_sid,)).fetchone()[0] == 1
    assert len(files_under(os.path.join(r.root, f"u{r.bob}"))) == 3
    actions = [a["action"] for a in models.list_audit_events(db, 500)]
    assert (actions.count("snapshot_delete"), actions.count("key_reset_execute")) == (4, 1)
    assert "event=key_resets executed=1" in caplog.text
    assert no_names(caplog.text, *r.pids, r.root)
    caplog.clear()
    tick(db)                                              # used up: nothing more to do
    actions = [a["action"] for a in models.list_audit_events(db, 500)]
    assert (actions.count("snapshot_delete"), actions.count("key_reset_execute")) == (4, 1)
    assert "event=key_resets" not in caplog.text


def test_the_files_go_before_the_row(db, settings, monkeypatch):
    r = Reset(db, settings, DUE)
    rows_at_file_delete = []
    real = snapshots.delete_snapshot_files

    def files_first(root, user_id, public_id):
        rows_at_file_delete.append(db.execute(
            "SELECT COUNT(*) FROM snapshots WHERE public_id = ?", (public_id,)).fetchone()[0])
        assert root == os.path.abspath(settings.snapshot_root)
        return real(root, user_id, public_id)

    monkeypatch.setattr(snapshots, "delete_snapshot_files", files_first)
    tick(db)
    assert rows_at_file_delete == [1] * 4 and r.rows() == []


def test_a_reset_that_is_not_due_does_nothing(db, settings):
    r = Reset(db, settings, NOT_DUE)
    files = r.files()
    tick(db)
    assert r.untouched() and r.files() == files
    tick(db, NOW + timedelta(seconds=1))                  # its hold is over
    assert r.key_state() == "revoked" and r.rows() == [] and r.files() == []


def test_a_pending_or_cancelled_reset_does_nothing(db, settings):
    r = Reset(db, settings, DUE)
    db.execute("UPDATE admin_approvals SET state = 'cancelled' WHERE id = ?", (r.aid,))
    tick(db)
    assert r.untouched()
    db.execute("""UPDATE admin_approvals SET state = 'pending', decided_by = NULL,
                  decided_at = NULL WHERE id = ?""", (r.aid,))
    tick(db)
    assert r.untouched()


# ---- the order, and a step that fails ---------------------------------------------------------

def test_the_steps_run_after_the_jobs_in_a_fixed_order(db, settings, monkeypatch):
    order = []

    def record(target, attr, name, result=0):
        monkeypatch.setattr(target, attr, lambda *a, **k: order.append(name) or result)

    record(engine, "_recover_stale_jobs", "recover")
    record(engine, "_fail_stale_captures", "stale_captures")
    record(engine, "_promote_ready_to_active", "promote")
    record(engine, "_expire_active", "expire")
    record(engine, "_start_due", "start")
    record(engine, "_run_pending", "jobs")               # B-112b-2 executes approvals in here
    record(tickets, "sweep", "ticket_sweep")
    record(keys, "execute_due_resets", "key_resets")
    record(engine, "_sweep_orphans", "orphans")
    tick(db)
    assert order == ["recover", "stale_captures", "promote", "expire", "start", "jobs",
                     "ticket_sweep", "key_resets", "orphans"]


def test_a_failing_sweep_does_not_stop_the_resets_or_the_tick(db, settings, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    r = Reset(db, settings, DUE)
    orphans = []
    monkeypatch.setattr(engine, "_sweep_orphans", lambda *a: orphans.append(1))
    name = ticket(settings, 1, NOW - timedelta(hours=1))

    def boom(now, mountinfo=None):
        raise OSError(5, "I/O error", os.path.join(settings.ticket_dir, name))

    monkeypatch.setattr(tickets, "sweep", boom)
    tick(db)
    assert r.key_state() == "revoked" and r.rows() == [] and orphans == [1]
    assert "ticket sweep step failed: OSError" in caplog.text
    assert no_names(caplog.text, name, settings.ticket_dir)


def test_an_unsafe_ticket_dir_is_reported_and_the_tick_goes_on(db, settings, monkeypatch,
                                                              caplog):
    caplog.set_level(logging.DEBUG)
    r = Reset(db, settings, DUE)
    name = ticket(settings, 1, NOW - timedelta(hours=1))
    os.chmod(settings.ticket_dir, 0o755)
    tick(db)
    assert os.listdir(settings.ticket_dir) == [name]      # sweep refuses an unsafe directory
    assert "ticket sweep step failed: TicketError" in caplog.text
    assert r.key_state() == "revoked"
    assert no_names(caplog.text, name, settings.ticket_dir)



def test_failed_row_kept_while_reservation_retryable_and_deleted_when_released(db, settings):
    w = World(db, settings.snapshot_root, state="cleaning")
    failed_sid, _ = saved_row(w, "2026-08-06T00:00:00Z", state="failed")
    db.execute("UPDATE snapshots SET reservation_id=?, delete_after=NULL, hold_approval_id=NULL, delete_requested_by=NULL WHERE id=?",
               (w.rid, failed_sid))
    orphan_sid, _ = saved_row(w, "2026-08-06T01:00:00Z", state="failed")
    db.execute("UPDATE snapshots SET reservation_id=NULL, delete_after=NULL, hold_approval_id=NULL, delete_requested_by=NULL WHERE id=?",
               (orphan_sid,))
    db.commit()
    tick(db)
    assert db.execute("SELECT 1 FROM snapshots WHERE id=?", (failed_sid,)).fetchone() is not None
    assert db.execute("SELECT 1 FROM snapshots WHERE id=?", (orphan_sid,)).fetchone() is None
    db.execute("UPDATE reservations SET state='released' WHERE id=?", (w.rid,))
    db.commit()
    tick(db)
    assert db.execute("SELECT 1 FROM snapshots WHERE id=?", (failed_sid,)).fetchone() is None

def test_a_reset_that_cannot_delete_a_file_is_rolled_back_and_retried(db, settings, monkeypatch,
                                                                    caplog):
    caplog.set_level(logging.DEBUG)
    r = Reset(db, settings, DUE)
    orphans = []
    monkeypatch.setattr(engine, "_sweep_orphans", lambda *a: orphans.append(1))
    stuck = snapshots.paths(r.root, r.w.uid, r.pids[1])["age"]
    os.unlink(stuck)
    os.mkdir(stuck)                                       # unlink of a directory fails
    tick(db)
    assert r.untouched() and not db.in_transaction
    assert orphans == [1]
    assert "key reset step failed: " in caplog.text
    assert no_names(caplog.text, *r.pids, r.root, "Traceback")
    os.rmdir(stuck)
    tick(db)                                              # the files already gone are fine
    assert r.key_state() == "revoked" and r.rows() == [] and r.files() == []
    assert orphans == [1, 1]


# ---- flag off: exactly as before --------------------------------------------------------------

def _slot_ends(monkeypatch, stubbed):
    """One ended slot on a setup without snapshots, ticked twice. Returns the results and the
    DB dump. `stubbed`: the two functions do nothing, as before X-WIRE-1."""
    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    with monkeypatch.context() as m:
        m.setattr(models, "utcnow", lambda: models.format_ts(NOW))
        if stubbed:
            m.setattr(tickets, "sweep", lambda *a, **k: 0)
            m.setattr(keys, "execute_due_resets", lambda *a, **k: 0)
        models.init_db(conn)
        mk_user(conn, "u1")
        sid = mk_setup(conn, "tb", ["wire"], dpu_hw_class="c")
        uc = mk_usecase(conn, "uc", ["wire"], hw_class="c")
        rid = mk_res(conn, sid, uc, T(7), T(9), state="active")
        results = [tick(conn), tick(conn)]
        assert models.reservation_by_id(conn, rid)["state"] == "released"
    dump = "\n".join(conn.iterdump())
    conn.close()
    return results, dump


def test_flag_off_a_tick_leaves_the_same_database_and_result(settings, monkeypatch):
    def never(*a, **k):
        raise AssertionError("the swap check must not run")

    monkeypatch.setattr(hostcheck, "require_safe_swap", never)
    wired, before = _slot_ends(monkeypatch, False), _slot_ends(monkeypatch, True)
    assert wired[0] == before[0]
    assert wired[1] == before[1]


def test_flag_off_no_ticket_dir_is_fine_and_is_not_created(db, settings, caplog):
    caplog.set_level(logging.DEBUG)
    os.rmdir(settings.ticket_dir)
    tick(db)
    assert not os.path.exists(settings.ticket_dir)
    assert not os.path.exists(settings.snapshot_root)
    assert "step failed" not in caplog.text


# ---- the swap check at engine start (Q-SWAP) --------------------------------------------------

@pytest.fixture
def start(settings, tmp_path, monkeypatch):
    """engine.main() on a file DB, with the real swap check reading a fake, unsafe /proc/swaps.
    `checks` counts the swap checks, `built` the runners built."""
    conn = models.connect(settings.db_path)
    models.init_db(conn)
    swaps = tmp_path / "swaps"
    swaps.write_text("Filename\tType\tSize\tUsed\tPriority\n/swap.img\tfile\t2097148\t0\t-2\n")
    sys_block = tmp_path / "sys-block"
    sys_block.mkdir()
    env = type("Start", (), {"conn": conn, "swaps": swaps, "checks": 0, "built": 0})()
    real_check, real_runner = hostcheck.require_safe_swap, runner.get_runner

    def check():
        env.checks += 1
        real_check(proc_swaps=str(swaps), sys_block=str(sys_block))

    def build(*a, **k):
        env.built += 1
        return real_runner(*a, **k)

    monkeypatch.setattr(hostcheck, "require_safe_swap", check)
    monkeypatch.setattr(runner, "get_runner", build)
    yield env
    conn.close()


def enable_snapshots(conn):
    sid = mk_setup(conn, "tb", ["wire"], dpu_hw_class="c")
    conn.execute("UPDATE setups SET snapshot_enabled = 1 WHERE id = ?", (sid,))


@pytest.mark.parametrize("argv", [[], ["--loop"]])
def test_start_is_refused_on_unsafe_swap_when_snapshots_are_in_use(start, monkeypatch, capsys,
                                                                  argv):
    enable_snapshots(start.conn)
    monkeypatch.setattr(engine, "tick", lambda *a, **k: pytest.fail("ticked"))
    monkeypatch.setattr(engine, "run_loop", lambda *a, **k: pytest.fail("looped"))
    monkeypatch.setattr(engine, "stop_on_sigterm", lambda: None)
    assert engine.main(argv) == 1
    assert capsys.readouterr().err == f"error: {hostcheck.UNSAFE}\n"
    assert (start.checks, start.built) == (1, 0)


def test_start_is_allowed_on_safe_swap_when_snapshots_are_in_use(start, capsys):
    enable_snapshots(start.conn)
    start.swaps.write_text("Filename\tType\tSize\tUsed\tPriority\n")
    assert engine.main([]) == 0
    assert "tick done" in capsys.readouterr().out
    assert (start.checks, start.built) == (1, 1)


def test_start_never_checks_swap_when_no_setup_has_snapshots(start, capsys):
    mk_setup(start.conn, "tb", ["wire"], dpu_hw_class="c")          # snapshot_enabled = 0
    assert engine.main([]) == 0
    assert "tick done" in capsys.readouterr().out
    assert (start.checks, start.built) == (0, 1)


def test_the_schema_checks_come_before_the_swap_check(start, capsys):
    enable_snapshots(start.conn)
    start.conn.execute("PRAGMA user_version = 13")
    assert engine.main([]) == 1
    assert "daolab init" in capsys.readouterr().err
    assert (start.checks, start.built) == (0, 0)
