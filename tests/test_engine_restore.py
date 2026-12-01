"""B-110: the engine's restore job (design §6 Restore; errata E-5/E-6; DDL v4.1 §4.1-§4.4;
task list Q-SSH/Q-RESTORE/Q-MEMBERS; FINDINGS §9.1 for the review decisions).

A `restore` job (jobs.snapshot_id set; B-108b creates it after writing the ticket) runs, for the
reservation's OWNER and only while the reservation is `active`:

  checks (setup snapshot-enabled, the snapshot is the owner's, on this setup, saved, unheld,
  three files, a strict hdr.json)  ->  swap check  ->  tickets.take with the real clock (S into
  memory; the ticket is gone)  ->  agecli.recipient_of(S) == hdr s_recipient  ->  stage
  (snapshot_stage.yml: ciphertext only)  ->  step `restore_started`  ->  transport.run_root(...,
  stdin=S)  ->  restored: audit | refused: failed, no residue | partial or transport failure:
  restore_incomplete:<public_id> + the SETUP quarantined (not the slot's IPs).

A replayed job (crash recovery) that finds `restore_started` goes to restore_incomplete +
quarantine without touching the DPU again. The snapshot row is never modified.

The mock runner stands in for the playbooks and a recording transport for ssh; the requires_age
tests at the end run the real daolab-restore.py through LocalTransport with the real age.
"""
import dataclasses
import gzip
import hashlib
import io
import json
import logging
import os
import shutil
import subprocess
import sys
import tarfile
from datetime import datetime, timedelta, timezone

import pytest

from service import (agecli, config, dputransport, engine, hostcheck, ipam, models, runner,
                     snapshots, tickets)
from service.dputransport import LocalTransport, TransportError
from service.runner import AnsibleRunner, MockRunner, RunResult
from service.scheduler import SchedConfig
from tests.conftest import NOW, T
from tests.test_snapshots import FAKE_S, S_RECIPIENT, World, mk_key, recipient  # noqa: F401

CANARY = FAKE_S.strip()                       # "AGE-SECRET-KEY-1" + 58 * "Q", built at run time
OTHER_RECIPIENT = recipient(5)
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAR = "2099-01-01T00:00:00Z"


class Crash(BaseException):
    """A crash: not an Exception, so nothing in the engine turns it into a result."""


class FakeTransport:
    """Records every run_root call (script, args, stdin, timeout); answers `answer`."""

    def __init__(self, answer=(0, {"status": "restored", "reason": "ok", "files": 4}), raise_=None):
        self.answer, self.raise_, self.calls = answer, raise_, []

    def run_root(self, script_path, args, stdin, timeout):
        self.calls.append({"script": script_path, "args": list(args), "stdin": stdin,
                           "timeout": timeout})
        if self.raise_ is not None:
            raise self.raise_
        return self.answer


class Rn(MockRunner):
    """MockRunner with a transport and an order log."""

    def __init__(self, transport=None, dpu_root=None, **kw):
        super().__init__(**kw)
        self.transport = transport
        self.dpu_root = dpu_root
        self.order = []

    def stage(self, res, step, **kw):
        self.order.append("stage")
        return super().stage(res, step, **kw)

    def unstage(self, res, step, **kw):
        self.order.append("unstage")
        return super().unstage(res, step, **kw)


@pytest.fixture
def settings(tmp_path, monkeypatch):
    tdir = tmp_path / "tickets"
    tdir.mkdir(mode=0o700)
    os.chmod(tdir, 0o700)
    s = dataclasses.replace(config.settings, snapshot_root=str(tmp_path / "snaps"),
                            snapshot_cap_bytes=1 << 20, ticket_dir=str(tdir),
                            artifacts_dir=str(tmp_path / "jobs"), restore_timeout_sec=600)
    monkeypatch.setattr(config, "settings", s)
    mi = tmp_path / "mountinfo"
    mi.write_text(f"30 1 0:40 / {tmp_path} rw,nosuid - tmpfs tmpfs rw\n")
    monkeypatch.setattr(engine, "TICKET_MOUNTINFO", str(mi))
    monkeypatch.setattr(hostcheck, "require_safe_swap", lambda *a, **k: None)
    return s


@pytest.fixture
def fake_recipient(monkeypatch):
    """agecli.recipient_of without age-keygen: the canary maps to S_RECIPIENT, anything else to
    another recipient. Records only that it was called (never the identity)."""
    calls = []

    def recipient_of(identity):
        calls.append(len(identity))
        return S_RECIPIENT if identity.strip() == CANARY else OTHER_RECIPIENT

    monkeypatch.setattr(agecli, "recipient_of", recipient_of)
    return calls


class RW:
    """A world for one restore: an active reservation (ends far in the future), its owner's key,
    a saved snapshot of that owner on that setup with its three files and a real hdr.json, the
    ticket written with S, and a pending restore job."""

    def __init__(self, db, s, enabled=1, s_recipient=S_RECIPIENT, payload=b"sealed-payload"):
        self.db, self.s = db, s
        self.w = World(db, s.snapshot_root, enabled=enabled, state="active")
        db.execute("UPDATE reservations SET end_at = ? WHERE id = ?", (FAR, self.w.rid))
        models.insert(db, "ip_pools", {"name": ipam.DEFAULT_POOL, "range_start": "10.30.0.100",
                                       "range_end": "10.30.0.109"}) \
            if models.ip_pool_by_name(db, ipam.DEFAULT_POOL) is None else None
        ipam.lease(db, self.w.rid, "backend")
        self.sid, self.pid = self.saved(payload=payload, s_recipient=s_recipient)

    def saved(self, user_id=None, setup_id=None, state="saved", held=False, payload=b"x",
              s_recipient=S_RECIPIENT, hdr_over=None):
        uid = user_id or self.w.uid
        pid = hashlib.md5(f"{uid}{setup_id}{state}{held}{os.urandom(4)}".encode()).hexdigest()
        key = mk_key(self.db, uid, self.w.admin) if uid != self.w.uid else self.w.key_id
        row = {"public_id": pid, "user_id": uid, "setup_id": setup_id or self.w.sid,
               "key_id": key, "state": state}
        if held:
            row.update(delete_after=FAR, delete_requested_by=uid)
        sid = models.insert(self.db, "snapshots", row)
        root = self.s.snapshot_root
        snapshots.ensure_dirs(root, uid)
        p = snapshots.paths(root, uid, pid)
        with open(p["age"], "wb") as fh:
            fh.write(payload)
        with open(p["key"], "wb") as fh:
            fh.write(b"key.age stand-in")
        snap = models.reservation_context(self.db, self.w.rid)
        hdr = {"format": snapshots.FORMAT, "compression": "gzip", "public_id": pid,
               "user_id": uid, "setup": snap["setup"], "hw_class": "c", "usecase": "uc",
               "created_at": models.utcnow(), "raw_bytes": 10240,
               "age_sha256": hashlib.sha256(payload).hexdigest(), "s_recipient": s_recipient,
               "profile": None}
        hdr.update(hdr_over or {})
        with open(p["hdr"], "w") as fh:
            json.dump(hdr, fh)
        return sid, pid

    def ticket(self, s=CANARY, pid=None):
        tickets.write(self.w.uid, pid or self.pid, s, mountinfo=engine.TICKET_MOUNTINFO)

    def ticket_files(self):
        return os.listdir(self.s.ticket_dir)

    def job(self, sid=None):
        return models.create_job(self.db, self.w.rid, "restore",
                                 snapshot_id=self.sid if sid is None else sid)

    def row(self, sid=None):
        return dict(self.db.execute("SELECT * FROM snapshots WHERE id = ?",
                                    (self.sid if sid is None else sid,)).fetchone())

    def jobrow(self, jid):
        return models.job_by_id(self.db, jid)

    def availability(self):
        return self.db.execute("SELECT availability FROM setups WHERE id = ?",
                               (self.w.sid,)).fetchone()[0]

    def lease_states(self):
        return [r["state"] for r in models.ip_leases_for_reservation(self.db, self.w.rid)]


def tick(db, rn, now=NOW):
    return engine.tick(db, now, rn, SchedConfig())


def audits(db, action):
    return [json.loads(a["detail"]) for a in reversed(models.list_audit_events(db, 500))
            if a["action"] == action]


def db_dump(db):
    return "\n".join(db.iterdump())


def steps(job):
    return [s["name"] for s in models.job_steps(job)]


@pytest.fixture
def rw(db, settings):
    return RW(db, settings)


# ---- the wiring: kinds, states, dispatch (flag-off parity) ------------------------------------

def test_restore_is_a_mutating_job_kind_and_create_job_stores_the_snapshot(rw):
    assert "restore" in models.JOB_KINDS and "restore" in models.MUTATING_JOB_KINDS
    jid = rw.job()
    assert rw.jobrow(jid)["snapshot_id"] == rw.sid
    other = models.create_job(rw.db, rw.w.rid, "health_probe")
    assert rw.jobrow(other)["snapshot_id"] is None
    assert "snapshot_restore" in models.AUDIT_ACTIONS


def test_no_existing_job_kind_changed_its_states_or_its_runner_function():
    assert {k: v for k, v in engine.EXPECTED_STATES.items() if k != "restore"} == {
        "deploy": ("provisioning", "ready", "active"), "cleanup": ("cleaning", "failed"),
        "health_probe": ("ready", "active"), "reconcile": ("quarantined", "failed")}
    assert engine.EXPECTED_STATES["restore"] == ("active",)
    rn = MockRunner()
    assert runner.method_for(rn, "deploy") == rn.deploy
    assert runner.method_for(rn, "cleanup") == rn.cleanup
    assert runner.method_for(rn, "health_probe") == rn.probe
    assert runner.method_for(rn, "reconcile") == rn.reconcile
    assert runner.method_for(rn, "restore") == rn.stage
    assert models.JOB_KINDS[:4] == ("deploy", "cleanup", "health_probe", "reconcile")
    assert models.MUTATING_JOB_KINDS[:3] == ("deploy", "cleanup", "reconcile")


def test_a_runner_that_cannot_stage_fails_the_job_before_the_ticket(rw, fake_recipient):
    class NoStage:
        def __getattr__(self, name):
            if name in ("stage", "unstage", "transport_for", "log_path_for", "tagged_vms",
                        "destroy_vms", "close"):
                raise AttributeError(name)
            return getattr(MockRunner(), name)
    rw.ticket()
    jid = rw.job()
    tick(rw.db, NoStage())
    assert rw.jobrow(jid)["state"] == "failed"
    assert len(rw.ticket_files()) == 1                     # never taken


def test_a_restore_on_a_reservation_that_is_not_active_is_refused(rw, fake_recipient):
    rw.db.execute("UPDATE reservations SET state = 'ready' WHERE id = ?", (rw.w.rid,))
    rw.ticket()
    t = FakeTransport()
    rn = Rn(t)
    jid = rw.job()
    tick(rw.db, rn, now=T(6))                              # before start_at: stays ready
    j = rw.jobrow(jid)
    assert (j["state"], j["error"]) == ("failed", "reservation is ready, expected active")
    assert rn.staged == [] and t.calls == [] and len(rw.ticket_files()) == 1


# ---- refusals before anything runs ------------------------------------------------------------

def _refused_before_anything(rw, jid, code, rn, t, before=None):
    j = rw.jobrow(jid)
    assert (j["state"], j["error"]) == ("failed", code)
    assert rn.staged == [] and rn.order == [] and t.calls == []
    assert len(rw.ticket_files()) == 1                     # the ticket was not taken
    assert rw.availability() == "available"
    if before is not None:
        assert rw.row() == before


def test_snapshots_off_on_the_setup_refuses_before_anything(db, settings, fake_recipient):
    rw = RW(db, settings, enabled=0)
    rw.ticket()
    before = rw.row()
    t = FakeTransport()
    rn = Rn(t)
    jid = rw.job()
    tick(db, rn)
    _refused_before_anything(rw, jid, "restore:snapshots_off", rn, t, before)
    assert fake_recipient == []


def test_another_users_snapshot_is_refused(rw, fake_recipient):
    from tests.conftest import mk_user
    bob = mk_user(rw.db, "bob")[0]
    sid, pid = rw.saved(user_id=bob)
    tickets.write(rw.w.uid, pid, CANARY, mountinfo=engine.TICKET_MOUNTINFO)
    before = rw.row(sid)
    t = FakeTransport()
    rn = Rn(t)
    jid = rw.job(sid)
    tick(rw.db, rn)
    _refused_before_anything(rw, jid, "restore:wrong_owner", rn, t)
    assert rw.row(sid) == before


def test_a_snapshot_of_another_setup_is_refused(rw, fake_recipient):
    from tests.conftest import mk_setup
    other = mk_setup(rw.db, "tb2", ["wire"], dpu_hw_class="c")
    sid, pid = rw.saved(setup_id=other)
    rw.ticket(pid=pid)
    t = FakeTransport()
    rn = Rn(t)
    jid = rw.job(sid)
    tick(rw.db, rn)
    _refused_before_anything(rw, jid, "restore:wrong_setup", rn, t)


@pytest.mark.parametrize("state", ["capturing", "failed"])
def test_a_snapshot_that_is_not_saved_is_refused(rw, fake_recipient, state):
    sid, pid = rw.saved(state=state)
    rw.ticket(pid=pid)
    t = FakeTransport()
    rn = Rn(t)
    jid = rw.job(sid)
    tick(rw.db, rn)
    _refused_before_anything(rw, jid, "restore:not_saved", rn, t)


def test_a_held_snapshot_is_refused(rw, fake_recipient):
    sid, pid = rw.saved(held=True)
    rw.ticket(pid=pid)
    before = rw.row(sid)
    t = FakeTransport()
    rn = Rn(t)
    jid = rw.job(sid)
    tick(rw.db, rn)
    _refused_before_anything(rw, jid, "restore:snapshot_held", rn, t)
    assert rw.row(sid) == before


@pytest.mark.parametrize("over,code", [
    ({"compression": "zstd"}, "restore:bad_compression"),
    ({"format": "other/1"}, "restore:bad_header"),
    ({"s_recipient": "AGE-SECRET-KEY-1"}, "restore:bad_header"),
    ({"age_sha256": "x"}, "restore:bad_header"),
    ({"setup": "elsewhere"}, "restore:bad_header"),
])
def test_a_bad_header_is_refused(rw, fake_recipient, over, code):
    sid, pid = rw.saved(hdr_over=over)
    rw.ticket(pid=pid)
    t = FakeTransport()
    rn = Rn(t)
    jid = rw.job(sid)
    tick(rw.db, rn)
    _refused_before_anything(rw, jid, code, rn, t)


def test_a_missing_snapshot_file_is_refused(rw, fake_recipient):
    os.unlink(snapshots.paths(rw.s.snapshot_root, rw.w.uid, rw.pid)["age"])
    rw.ticket()
    t = FakeTransport()
    rn = Rn(t)
    jid = rw.job()
    tick(rw.db, rn)
    _refused_before_anything(rw, jid, "restore:files_missing", rn, t)


def test_unsafe_swap_refuses_before_the_ticket_is_taken(rw, fake_recipient, monkeypatch):
    def unsafe(*a, **k):
        raise hostcheck.HostCheckError(hostcheck.UNSAFE)
    rw.ticket()
    monkeypatch.setattr(hostcheck, "require_safe_swap", unsafe)
    t = FakeTransport()
    rn = Rn(t)
    jid = rw.job()
    tick(rw.db, rn)
    _refused_before_anything(rw, jid, "restore:swap_unsafe", rn, t)


def test_no_transport_refuses_before_the_ticket_is_taken(rw, fake_recipient):
    rw.ticket()
    rn = Rn(None)
    jid = rw.job()
    tick(rw.db, rn)
    _refused_before_anything(rw, jid, "restore:transport", rn, FakeTransport())


# ---- the ticket ---------------------------------------------------------------------------------

def test_a_missing_ticket_fails_with_ticket_missing_and_nothing_is_staged(rw, fake_recipient):
    t = FakeTransport()
    rn = Rn(t)
    before = rw.row()
    jid = rw.job()
    tick(rw.db, rn)
    j = rw.jobrow(jid)
    assert (j["state"], j["error"]) == ("failed", "ticket:missing")
    assert rn.staged == [] and t.calls == [] and fake_recipient == []
    assert rw.row() == before and rw.availability() == "available"


def test_an_expired_ticket_fails_with_ticket_invalid_and_is_removed(rw, fake_recipient):
    rw.ticket()
    [name] = rw.ticket_files()
    old = datetime.now(timezone.utc).timestamp() - 400
    os.utime(os.path.join(rw.s.ticket_dir, name), (old, old))
    t = FakeTransport()
    rn = Rn(t)
    jid = rw.job()
    tick(rw.db, rn)
    j = rw.jobrow(jid)
    assert (j["state"], j["error"]) == ("failed", "ticket:invalid")
    assert rn.staged == [] and t.calls == [] and rw.ticket_files() == []


def test_the_ticket_is_checked_against_the_real_clock_not_the_ticks(rw, fake_recipient):
    """DECISION 1: the tick's `now` (NOW, months before the ticket's mtime here) is not used for
    the TTL; the wall clock at the moment of take is."""
    rw.ticket()
    t = FakeTransport()
    rn = Rn(t)
    jid = rw.job()
    tick(rw.db, rn, now=NOW)
    assert rw.jobrow(jid)["state"] == "succeeded", rw.jobrow(jid)["error"]
    assert rw.ticket_files() == []


def test_a_wrong_s_never_reaches_the_dpu(rw, fake_recipient):
    rw.ticket(s=("AGE-SECRET-KEY-1" + "Z" * 58).encode())
    t = FakeTransport()
    rn = Rn(t)
    before = rw.row()
    jid = rw.job()
    tick(rw.db, rn)
    j = rw.jobrow(jid)
    assert (j["state"], j["error"]) == ("failed", "snapshot_key_mismatch")
    assert rn.staged == [] and t.calls == [] and rw.ticket_files() == []
    assert rw.row() == before


def test_an_age_error_on_the_recipient_check_is_a_fixed_code(rw, monkeypatch):
    def broken(identity):
        raise agecli.AgeError(agecli.RECIPIENT_FAILED)
    monkeypatch.setattr(agecli, "recipient_of", broken)
    rw.ticket()
    t = FakeTransport()
    rn = Rn(t)
    jid = rw.job()
    tick(rw.db, rn)
    assert rw.jobrow(jid)["error"] == "restore:age_error"
    assert rn.staged == [] and t.calls == []


# ---- the happy path and its order ----------------------------------------------------------------

def test_restored_stages_then_marks_then_runs_with_s_on_stdin_and_audits(rw, fake_recipient):
    rw.ticket()
    before = rw.row()
    t = FakeTransport()
    rn = Rn(t, dpu_root=None)
    jid = rw.job()
    tick(rw.db, rn)
    j = rw.jobrow(jid)
    assert j["state"] == "succeeded", j["error"]
    assert rn.order == ["stage"]
    names = steps(j)
    assert names.index("restore_started") > names.index("stage_snapshot")
    [call] = t.calls
    assert call["stdin"].strip() == CANARY
    assert call["script"] == "/var/lib/daolab/restore/daolab-restore.py"
    ct = f"/var/lib/daolab/restore/{rw.pid}.age"
    assert call["args"] == ["--home", "/home/lab", "--skel", "/etc/skel", "--owner-uid",
                            str(os.getuid()), "--ciphertext", ct, "--compression", "gzip",
                            "--cap-bytes", str(1 << 20), "--age", "/usr/local/bin/age"]
    assert "--test-nonroot" not in call["args"]
    assert call["timeout"] == 600
    assert rw.row() == before
    [a] = audits(rw.db, "snapshot_restore")
    assert a == {"job": jid, "attempt": 1, "snapshot_id": rw.sid, "public_id": rw.pid,
                 "status": "restored", "reason": "ok", "files": 4, "replay": "none"}
    assert rw.availability() == "available" and rw.lease_states() == ["leased"]
    assert rw.ticket_files() == []


def test_the_stage_gets_the_snapshot_file_and_its_sha_only(rw, fake_recipient):
    rw.ticket()
    seen = []

    class Rec(Rn):
        def stage(self, res, step, **kw):
            seen.append(kw)
            return super().stage(res, step, **kw)
    rn = Rec(FakeTransport())
    rw.job()
    tick(rw.db, rn)
    [kw] = seen
    p = snapshots.paths(os.path.abspath(rw.s.snapshot_root), rw.w.uid, rw.pid)
    hdr = json.load(open(p["hdr"]))
    assert kw == {"public_id": rw.pid, "src": p["age"], "age_sha256": hdr["age_sha256"]}


def test_the_profile_replay_hook_is_skipped_by_default(rw, fake_recipient):
    rw.ticket()
    called = []

    class WithReplay(Rn):
        def replay(self, *a, **k):
            called.append(True)
            return RunResult(ok=True)
    rn = WithReplay(FakeTransport())
    jid = rw.job()
    tick(rw.db, rn)
    assert rw.jobrow(jid)["state"] == "succeeded" and called == []
    assert engine.RESTORE_REPLAY_ENABLED is True


# ---- refused / partial / transport failure ----------------------------------------------------

def test_refused_fails_the_job_with_no_residue_and_no_quarantine(rw, fake_recipient):
    rw.ticket()
    t = FakeTransport((1, {"status": "refused", "reason": "home_not_empty", "files": 0}))
    rn = Rn(t)
    before = rw.row()
    jid = rw.job()
    tick(rw.db, rn)
    j = rw.jobrow(jid)
    assert (j["state"], j["error"]) == ("failed", "restore_refused:home_not_empty")
    assert rw.availability() == "available" and rw.lease_states() == ["leased"]
    assert "unstage" not in rn.order
    assert rw.row() == before
    assert audits(rw.db, "snapshot_restore")[-1]["status"] == "refused"


@pytest.mark.parametrize("answer", [
    (1, {"status": "partial", "reason": "tar_failed", "files": 3}),
    (1, {"status": "restored", "reason": "ok", "files": 3}),          # inconsistent rc
    (0, {"status": "refused", "reason": "x", "files": 0}),            # inconsistent rc
])
def test_partial_quarantines_the_setup_only_and_raises_restore_incomplete(rw, fake_recipient,
                                                                          answer):
    rw.ticket()
    rn = Rn(FakeTransport(answer))
    before = rw.row()
    jid = rw.job()
    tick(rw.db, rn)
    j = rw.jobrow(jid)
    assert j["state"] == "failed"
    assert j["error"] == f"residue after restore: restore_incomplete:{rw.pid}"
    assert rw.availability() == "quarantined"
    assert rw.lease_states() == ["leased"]                 # Q-5: the slot's IPs are not touched
    assert rw.w.res()["state"] == "active"
    assert rw.row() == before
    assert audits(rw.db, "snapshot_restore")[-1]["status"] == "partial"


@pytest.mark.parametrize("err", ["dputransport:timeout", "dputransport:exec",
                                 "dputransport:bad_report"])
def test_a_transport_failure_is_restore_incomplete_and_unstages(rw, fake_recipient, err):
    rw.ticket()
    rn = Rn(FakeTransport(raise_=TransportError(err)))
    jid = rw.job()
    tick(rw.db, rn)
    j = rw.jobrow(jid)
    assert j["error"] == f"residue after restore: restore_incomplete:{rw.pid}"
    assert rn.order == ["stage", "unstage"]
    assert rw.availability() == "quarantined" and rw.lease_states() == ["leased"]


def test_a_stage_failure_unstages_and_never_runs_the_transport(rw, fake_recipient):
    rw.ticket()
    t = FakeTransport()
    rn = Rn(t)
    rn.fail_stage = True
    before = rw.row()
    jid = rw.job()
    tick(rw.db, rn)
    j = rw.jobrow(jid)
    assert (j["state"], j["error"]) == ("failed", "restore:stage_failed")
    assert rn.order == ["stage", "unstage"] and t.calls == []
    assert rw.availability() == "available"
    assert "restore_started" not in steps(j)
    assert rw.row() == before


def test_a_bad_stage_report_unstages(rw, fake_recipient):
    rw.ticket()
    t = FakeTransport()

    class Bad(Rn):
        def stage(self, res, step, **kw):
            self.order.append("stage")
            return RunResult(ok=True), {"staged": True, "owner_uid": "0; id"}
    rn = Bad(t)
    jid = rw.job()
    tick(rw.db, rn)
    assert rw.jobrow(jid)["error"] == "restore:bad_stage_report"
    assert rn.order == ["stage", "unstage"] and t.calls == []


# ---- Q-2: a replay after the DPU run started -------------------------------------------------

def test_a_replayed_job_that_had_started_is_restore_incomplete_not_ticket_missing(rw,
                                                                                  fake_recipient):
    rw.ticket()
    t = FakeTransport(raise_=Crash())
    rn = Rn(t)
    before = rw.row()
    jid = rw.job()
    with pytest.raises(Crash):
        tick(rw.db, rn)
    j = rw.jobrow(jid)
    assert j["state"] == "running" and "restore_started" in steps(j)
    later = datetime.now(timezone.utc) + timedelta(hours=2)
    t.raise_ = None
    tick(rw.db, rn, now=later)                              # crash recovery requeues, then runs
    j = rw.jobrow(jid)
    assert j["state"] == "failed"
    assert j["error"] == f"residue after restore: restore_incomplete:{rw.pid}"
    assert len(t.calls) == 1                                # the DPU is not contacted again
    assert rw.availability() == "quarantined" and rw.lease_states() == ["leased"]
    assert rw.row() == before


def test_a_replayed_job_that_had_not_started_fails_on_the_spent_ticket(rw, fake_recipient):
    rw.ticket()

    class CrashStage(Rn):
        def stage(self, res, step, **kw):
            raise Crash
    rn = CrashStage(FakeTransport())
    jid = rw.job()
    with pytest.raises(Crash):
        tick(rw.db, rn)
    later = datetime.now(timezone.utc) + timedelta(hours=2)
    tick(rw.db, Rn(FakeTransport()), now=later)
    j = rw.jobrow(jid)
    assert (j["state"], j["error"]) == ("failed", "ticket:missing")
    assert rw.availability() == "available"


# ---- Q-5: quarantine semantics --------------------------------------------------------------------

def test_other_callers_of_quarantine_setup_still_quarantine_the_leases(db, settings):
    """A cleanup with residue (flag off) quarantines the setup AND the reservation's leases."""
    w = World(db, settings.snapshot_root, enabled=0, state="cleaning")
    if models.ip_pool_by_name(db, ipam.DEFAULT_POOL) is None:
        models.insert(db, "ip_pools", {"name": ipam.DEFAULT_POOL, "range_start": "10.30.0.100",
                                       "range_end": "10.30.0.109"})
    ipam.lease(db, w.rid, "backend")
    models.create_job(db, w.rid, "cleanup")
    tick(db, MockRunner(fail=frozenset({"cleanup"})))
    assert [r["state"] for r in models.ip_leases_for_reservation(db, w.rid)] == ["quarantined"]
    assert db.execute("SELECT availability FROM setups WHERE id = ?",
                      (w.sid,)).fetchone()[0] == "quarantined"


def test_partial_then_a_clean_end_of_slot_cleanup_frees_the_setup_and_the_ips(rw, fake_recipient,
                                                                              monkeypatch):
    monkeypatch.setattr(agecli, "keygen", lambda: (FAKE_S, S_RECIPIENT))
    monkeypatch.setattr(agecli, "encrypt_to",
                        lambda r, d: b"wrapped:" + hashlib.sha256(d).hexdigest().encode())
    rw.ticket()
    rn = Rn(FakeTransport((1, {"status": "partial", "reason": "tar_failed", "files": 1})))
    rw.job()
    tick(rw.db, rn)
    assert rw.availability() == "quarantined" and rw.lease_states() == ["leased"]
    end = datetime.now(timezone.utc) + timedelta(minutes=1)
    rw.db.execute("UPDATE reservations SET end_at = ? WHERE id = ?",
                  (models.format_ts(end - timedelta(minutes=2)), rw.w.rid))
    tick(rw.db, rn, now=end)                                 # active -> cleaning + cleanup
    assert rw.w.res()["state"] == "released"
    assert rw.availability() == "available"
    assert rw.lease_states() == ["released"]


# ---- rule 8: the canary --------------------------------------------------------------------------

def _search(root, needle: bytes, skip=()):
    hits = []
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            p = os.path.join(dirpath, name)
            if p in skip or os.path.islink(p):
                continue
            try:
                with open(p, "rb") as fh:
                    if needle in fh.read():
                        hits.append(os.path.relpath(p, root))
            except OSError:
                pass
    return hits


def test_canary_s_appears_nowhere_but_the_transports_stdin(rw, fake_recipient, caplog, tmp_path):
    caplog.set_level(logging.DEBUG)
    rw.ticket()
    t = FakeTransport((1, {"status": "partial", "reason": "tar_failed", "files": 1}))
    rn = Rn(t)
    jid = rw.job()
    tick(rw.db, rn)
    assert t.calls[0]["stdin"].strip() == CANARY
    assert not any(CANARY.decode() in a for a in t.calls[0]["args"] + [t.calls[0]["script"]])
    assert CANARY.decode() not in caplog.text
    assert CANARY.decode() not in db_dump(rw.db)
    assert CANARY.decode() not in json.dumps(dict(rw.jobrow(jid)))
    assert _search(str(tmp_path), CANARY) == []
    assert not any(CANARY.decode() in v for v in os.environ.values())


def test_the_ansible_stage_gets_no_s_in_extravars_or_env(rw, tmp_path):
    seen = []

    def run(**kw):
        seen.append(kw)
        os.makedirs(kw["private_data_dir"], exist_ok=True)
        with open(os.path.join(kw["private_data_dir"], "output.json"), "w") as fh:
            json.dump({"staged": True, "owner_uid": 1001}, fh)
        return type("R", (), {"status": "successful", "rc": 0})()
    ar = AnsibleRunner(rw.s, run=run)
    ctx = {**models.reservation_context(rw.db, rw.w.rid), "job_id": 99, "job_created_at": "x"}
    p = snapshots.paths(rw.s.snapshot_root, rw.w.uid, rw.pid)
    result, report = ar.stage(ctx, lambda *a, **k: None, public_id=rw.pid, src=p["age"],
                              age_sha256="a" * 64)
    assert result.ok and report == {"staged": True, "owner_uid": 1001}
    [kw] = seen
    assert kw["playbook"] == "snapshot_stage.yml"
    ev = kw["extravars"]
    assert (ev["daolab_restore_public_id"], ev["daolab_restore_src"],
            ev["daolab_restore_sha256"]) == (rw.pid, p["age"], "a" * 64)
    assert CANARY.decode() not in json.dumps(ev) + json.dumps(kw["envvars"])
    result = ar.unstage(ctx, lambda *a, **k: None, public_id=rw.pid)
    assert seen[-1]["extravars"]["daolab_restore_unstage"] is True
    assert "daolab_restore_src" not in seen[-1]["extravars"]


@pytest.mark.parametrize("kw", [{"public_id": "X" * 32}, {"src": "relative.age"},
                                {"age_sha256": "z" * 64}])
def test_bad_stage_inputs_never_start_a_playbook(rw, kw):
    seen = []
    ar = AnsibleRunner(rw.s, run=lambda **k: seen.append(k))
    args = {"public_id": rw.pid, "src": f"/x/{rw.pid}.age", "age_sha256": "a" * 64, **kw}
    result, report = ar.stage({"id": 1, "job_id": 1}, lambda *a, **k: None, **args)
    assert not result.ok and report is None and seen == []


def test_the_ansible_runner_builds_an_ssh_transport_from_the_inventory(rw, tmp_path):
    kh = tmp_path / "kh"
    kh.write_text("x\n")
    s = dataclasses.replace(rw.s, inventory=os.path.join(REPO, "inventory", "hosts.yml"),
                            ssh_known_hosts=str(kh))
    ar = AnsibleRunner(s, run=lambda **k: None)
    t = ar.transport_for({"members": [{"name": "dpu-01", "kind": "dpu", "host": "dpu-01-xcp"},
                                      {"name": "tg-01", "kind": "nic", "host": "tg-01-xcp"}]})
    assert isinstance(t, dputransport.SshTransport)
    assert (t.host, t.user, t.known_hosts) == ("10.68.0.190", "dao-test", str(kh))
    with pytest.raises(TransportError, match="dputransport:inventory"):
        ar.transport_for({"members": [{"name": "nope", "kind": "dpu", "host": "x"}]})
    with pytest.raises(TransportError, match="dputransport:inventory"):
        ar.transport_for({"members": []})


# ---- end to end: the real script and the real age through LocalTransport --------------------------

def _age(var, default):
    return shutil.which(os.environ.get(var) or default)


class Board:
    """The fake DPU root LocalTransport maps /home, /etc/skel, /var/lib/daolab and
    /usr/local/bin/age into; the MockRunner stages into the same root."""

    def __init__(self, tmp_path):
        self.root = tmp_path / "dpu"
        self.home = self.root / "home" / "lab"
        self.skel = self.root / "etc" / "skel"
        self.skel.mkdir(parents=True)
        (self.skel / ".bashrc").write_text("# skel\n")
        self.home.mkdir(parents=True)
        shutil.copy2(self.skel / ".bashrc", self.home / ".bashrc")
        bindir = self.root / "usr" / "local" / "bin"
        bindir.mkdir(parents=True)
        os.symlink(_age("DAOLAB_AGE_BIN", "age"), bindir / "age")
        self.mountinfo = tmp_path / "dpu-mountinfo"
        self.mountinfo.write_text("22 1 8:2 / / rw - ext4 /dev/sda2 rw\n")

    def transport(self):
        return LocalTransport(prefix=str(self.root), python=sys.executable,
                              extra_args=["--test-nonroot", "--mountinfo", str(self.mountinfo)])


def _payload():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as t:
        d = tarfile.TarInfo(".")
        d.type, d.mode, d.uid, d.gid = tarfile.DIRTYPE, 0o750, os.getuid(), os.getgid()
        t.addfile(d)
        for name, data in (("./notes.txt", b"my work\n"), ("./proj/main.c", b"int main(){}\n")):
            i = tarfile.TarInfo(name)
            i.size, i.mode, i.uid, i.gid = len(data), 0o644, os.getuid(), os.getgid()
            t.addfile(i, io.BytesIO(data))
    return gzip.compress(buf.getvalue(), compresslevel=1, mtime=0)


def _seal(recipient_, payload):
    return subprocess.run([_age("DAOLAB_AGE_BIN", "age"), "-r", recipient_], input=payload,
                          check=True, capture_output=True).stdout


@pytest.mark.requires_age
def test_end_to_end_a_real_s_restores_and_appears_nowhere(db, settings, tmp_path, caplog,
                                                          monkeypatch):
    caplog.set_level(logging.DEBUG)
    idf = tmp_path / "s-identity.txt"
    subprocess.run([_age("DAOLAB_AGE_KEYGEN_BIN", "age-keygen"), "-o", str(idf)], check=True,
                   capture_output=True)
    s_line = next(l for l in idf.read_bytes().splitlines() if l.startswith(b"AGE-SECRET-KEY-1"))
    s_rcpt = subprocess.run([_age("DAOLAB_AGE_KEYGEN_BIN", "age-keygen"), "-y", str(idf)],
                            check=True, capture_output=True).stdout.decode().strip()
    s_cfg = dataclasses.replace(config.settings, age_bin=_age("DAOLAB_AGE_BIN", "age"),
                                age_keygen_bin=_age("DAOLAB_AGE_KEYGEN_BIN", "age-keygen"))
    monkeypatch.setattr(config, "settings", s_cfg)
    sealed = _seal(s_rcpt, _payload())
    rw = RW(db, s_cfg, s_recipient=s_rcpt, payload=sealed)
    rw.ticket(s=s_line)
    board = Board(tmp_path)
    t = board.transport()
    rn = Rn(t, dpu_root=str(board.root))
    before = rw.row()
    jid = rw.job()
    tick(db, rn)
    j = rw.jobrow(jid)
    assert j["state"] == "succeeded", (j["error"], j["steps"])
    assert (board.home / "notes.txt").read_text() == "my work\n"
    assert (board.home / "proj" / "main.c").exists()
    assert not (board.root / "var" / "lib" / "daolab" / "restore" / f"{rw.pid}.age").exists()
    assert audits(db, "snapshot_restore")[-1]["files"] == 2
    assert rw.row() == before
    # S reached only the transport's stdin
    [call] = t.calls
    assert call["stdin"].strip() == s_line
    assert "--test-nonroot" not in call["args"]
    for needle in (s_line, s_line.decode()):
        n = needle if isinstance(needle, bytes) else needle.encode()
        assert _search(str(tmp_path), n, skip=(str(idf),)) == []
    text = s_line.decode()
    assert text not in caplog.text and text not in db_dump(db)
    assert not any(text in a for a in call["argv"])
    assert text not in json.dumps(call["env"])


@pytest.mark.requires_age
def test_end_to_end_the_canary_s_is_refused_by_age_on_the_dpu(rw, fake_recipient, tmp_path,
                                                              caplog):
    """With the canary as S (recipient check faked to pass), the real script runs the real age,
    which can't decrypt: refused age_failed, no residue, home untouched, and the canary is in no
    file, log, DB row, argv or environment."""
    caplog.set_level(logging.DEBUG)
    p = snapshots.paths(rw.s.snapshot_root, rw.w.uid, rw.pid)
    other = tmp_path / "other.txt"
    subprocess.run([_age("DAOLAB_AGE_KEYGEN_BIN", "age-keygen"), "-o", str(other)], check=True,
                   capture_output=True)
    rcpt = subprocess.run([_age("DAOLAB_AGE_KEYGEN_BIN", "age-keygen"), "-y", str(other)],
                          check=True, capture_output=True).stdout.decode().strip()
    sealed = _seal(rcpt, _payload())
    with open(p["age"], "wb") as fh:
        fh.write(sealed)
    hdr = json.load(open(p["hdr"]))
    hdr["age_sha256"] = hashlib.sha256(sealed).hexdigest()
    with open(p["hdr"], "w") as fh:
        json.dump(hdr, fh)
    rw.ticket()
    board = Board(tmp_path)
    t = board.transport()
    rn = Rn(t, dpu_root=str(board.root))
    jid = rw.job()
    tick(rw.db, rn)
    j = rw.jobrow(jid)
    assert (j["state"], j["error"]) == ("failed", "restore_refused:age_failed")
    assert rw.availability() == "available"
    assert sorted(os.listdir(board.home)) == [".bashrc"]
    assert not (board.root / "var" / "lib" / "daolab" / "restore" / f"{rw.pid}.age").exists()
    assert t.calls[0]["stdin"].strip() == CANARY
    assert _search(str(tmp_path), CANARY) == []
    assert CANARY.decode() not in caplog.text and CANARY.decode() not in db_dump(rw.db)
    assert not any(CANARY.decode() in a for a in t.calls[0]["argv"])
    assert CANARY.decode() not in json.dumps(t.calls[0]["env"])
