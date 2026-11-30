"""B-112b-2: the tripwire in the engine (design v1.1 §3; task list Q-BASELINE).

After every verify_clean (cleanup and reconcile jobs, snapshot-enabled or not), a setup whose
DPU's hw_class has a baseline in settings.tripwire_dir is checked: findings are residue
(tripwire:<class>:<count>), so the existing quarantine path applies and a later clean run frees
the setup. No baseline: skipped and counted, everything else exactly as before. A check that
can't give a result is never clean.

Two admins can accept a finding (once, the same reservation, exactly that class + count +
baseline version) or have the synthetic baseline replaced (version N+1, N kept). The engine
executes the approved request in the next run; approval alone frees nothing.

`Board` is a mock runner with a fake DPU: {class: set of fingerprints}, compared with the
baseline it is handed exactly as playbooks/files/daolab-tripwire.py compares. Every fingerprint
and planted name is made at run time.
"""
import dataclasses
import hashlib
import json
import logging
import os
import stat

import pytest

from service import approvals, config, dputransport, engine, ipam, models, runner, tripwire
from service.runner import (CLEANUP_STEPS, RECONCILE_STEPS, VERIFY_CLEAN_STEPS, AnsibleRunner,
                            MockRunner, RunResult)
from service.scheduler import SchedConfig
from tests.conftest import NOW, T, mk_res, mk_setup, mk_usecase, mk_user
from tests.test_ansible_runner import FakeRun, Steps, ev
from tests.test_snapshots import World, fake_age, snap_settings  # noqa: F401

HW = "c"                                     # what the fixtures' DPUs run
PLANT = "zq7plant"


def fp(text):
    return hashlib.sha256(text.encode()).hexdigest()


def clean_board():
    return {c: {fp(f"{c}-base-{i}") for i in range(3)} for c in tripwire.CLASSES}


def collect_line(board):
    return (json.dumps({"classes": {c: {"fingerprints": sorted(board[c])}
                                    for c in tripwire.CLASSES}}) + "\n").encode()


class Board(MockRunner):
    """MockRunner plus a fake DPU for the tripwire. `fail` modes: `broken` replaces the answer
    (a tuple) or raises (an exception); `swap` runs just before a collect."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.board = clean_board()
        self.runs, self.docs, self.broken, self.swap = [], [], None, None
        self.order = []

    def verify_clean(self, res, step):
        self.order.append("verify")
        return super().verify_clean(res, step)

    def wipe(self, res, step, *, allowed):
        self.order.append("wipe")
        return super().wipe(res, step, allowed=allowed)

    def tripwire(self, res, step, *, mode, data):
        self.order.append("tripwire")
        self.runs.append(mode)
        self.docs.append(data)
        if mode == "collect" and self.swap is not None:
            self.swap()
        if isinstance(self.broken, Exception):
            raise self.broken
        if self.broken is not None:
            return self.broken
        doc = json.loads(data)
        if mode == "collect":
            assert set(doc) == {"format", "ignore"}
            return 0, collect_line(self.board)
        lines = [f"tripwire:{c}:{len(self.board[c] ^ set(doc['classes'][c]['fingerprints']))}"
                 for c in tripwire.CLASSES
                 if self.board[c] != set(doc["classes"][c]["fingerprints"])]
        return 0, ("\n".join(lines or ["tripwire:ok"]) + "\n").encode()

    def plant(self, cls, n=1, tag=""):
        for i in range(n):
            self.board[cls].add(fp(f"{PLANT}-{cls}-{tag}-{i}"))


class Env:
    def __init__(self, db, tdir):
        self.db, self.dir = db, tdir
        self.sid = mk_setup(db, "tb", ["wire"], dpu_hw_class=HW)
        # the use case's own class differs: the DPU's recorded class is what counts
        self.uc = mk_usecase(db, "uc", ["wire"], hw_class="other-class")
        models.insert(db, "ip_pools", {"name": ipam.DEFAULT_POOL, "range_start": "10.30.0.100",
                                       "range_end": "10.30.0.109"})
        for name in ("adm-a", "adm-b"):
            mk_user(db, name, "admin")

    def admin(self, name):
        return self.db.execute("SELECT * FROM users WHERE username = ?", (name,)).fetchone()

    def book(self, state="cleaning", setup=None, hour=7):
        return mk_res(self.db, setup or self.sid, self.uc, T(hour), T(hour + 1), state=state)

    def job(self, rid, kind="cleanup"):
        return models.create_job(self.db, rid, kind)

    def tick(self, rn):
        return engine.tick(self.db, NOW, rn, SchedConfig())

    def state(self, rid):
        return models.reservation_by_id(self.db, rid)["state"]

    def availability(self, sid=None):
        return self.db.execute("SELECT availability FROM setups WHERE id = ?",
                               (sid or self.sid,)).fetchone()[0]

    def audits(self, action):
        return [json.loads(a["detail"]) for a in reversed(models.list_audit_events(self.db, 500))
                if a["action"] == action]

    def steps(self, jid):
        return [(s["name"], s["state"], s.get("detail"))
                for s in models.job_steps(models.job_by_id(self.db, jid))]

    def approval(self, aid):
        return self.db.execute("SELECT * FROM admin_approvals WHERE id = ?", (aid,)).fetchone()

    def request(self, action, target=HW):
        return approvals.request(self.db, action, target, self.admin("adm-a"))

    def approve(self, aid):
        approvals.decide(self.db, aid, self.admin("adm-b"), True, models.utcnow())

    def approved(self, action, target=HW):
        aid = self.request(action, target)
        self.approve(aid)
        return aid

    def force_clean(self, rn, rid):
        jid = self.job(rid, "reconcile")
        self.tick(rn)
        return jid

    def hit(self, rn, **plants):
        """A finished booking whose cleanup found something: quarantined."""
        for cls, n in plants.items():
            rn.plant(cls, n)
        rid = self.book()
        self.job(rid)
        self.tick(rn)
        assert self.state(rid) == "quarantined" and self.availability() == "quarantined"
        return rid


def baseline(version=1, board=None, hw=HW, ignore=None):
    return tripwire.build_baseline(collect_line(board or clean_board()), hw, version, ignore)


def write(tdir, doc, name=None):
    path = os.path.join(tdir, name or f"synthetic-{doc['hw_class']}.json")
    with open(path, "wb") as fh:
        fh.write((json.dumps(doc, indent=2) + "\n").encode())
    return path


@pytest.fixture
def tdir(tmp_path, monkeypatch):
    d = tmp_path / "tripwire"
    d.mkdir()
    monkeypatch.setattr(config, "settings",
                        dataclasses.replace(config.settings, tripwire_dir=str(d)))
    return str(d)


@pytest.fixture
def env(db, tdir):
    return Env(db, tdir)


@pytest.fixture
def path(env, tdir):
    return write(tdir, baseline(ignore={"tmp": ["tmp/noise-*"]}))


# ---- settings ---------------------------------------------------------------------------------

def test_tripwire_dir_is_a_setting(monkeypatch):
    monkeypatch.delenv("DAOLAB_TRIPWIRE_DIR", raising=False)
    assert config.Settings.from_env().tripwire_dir == "./deploy/tripwire"
    monkeypatch.setenv("DAOLAB_TRIPWIRE_DIR", "/etc/daolab/tripwire")
    assert config.Settings.from_env().tripwire_dir == "/etc/daolab/tripwire"


def test_the_audit_actions_are_listed():
    assert {"tripwire_accept", "tripwire_rebaseline"} <= set(models.AUDIT_ACTIONS)


# ---- no baseline: exactly as before -----------------------------------------------------------

@pytest.mark.parametrize("kind,state,steps,audit_keys", [
    ("cleanup", "cleaning", CLEANUP_STEPS,
     {"job", "attempt", "ok", "cleanup_ok", "reconcile_attempts", "residue", "error"}),
    ("reconcile", "quarantined", RECONCILE_STEPS,
     {"job", "attempt", "ok", "reconcile_ok", "residue", "error"})])
def test_without_a_baseline_the_check_is_skipped_counted_and_nothing_else_changes(
        env, caplog, kind, state, steps, audit_keys):
    rn = Board()
    rn.plant("sudo")
    rid = env.book(state)
    jid = env.job(rid, kind)
    with caplog.at_level(logging.WARNING):
        out = env.tick(rn)
    assert env.state(rid) == "released" and env.availability() == "available"
    assert rn.runs == [] and out.tripwire_skipped == 1
    assert "event=tripwire_skipped" in caplog.text and "count=1" in caplog.text
    assert [s[0] for s in env.steps(jid)] == list(steps) + list(VERIFY_CLEAN_STEPS)
    [detail] = env.audits(kind)
    assert set(detail) == audit_keys                     # no new key


def test_a_baseline_for_another_class_or_the_use_cases_class_is_no_baseline(env, tdir):
    write(tdir, baseline(hw="other-class"))              # the use case's class, not the DPU's
    rn, rid = Board(), env.book()
    env.job(rid)
    assert env.tick(rn).tripwire_skipped == 1
    assert rn.runs == [] and env.state(rid) == "released"


@pytest.mark.parametrize("hw", [None, "../c", "C", "c\n"])
def test_a_dpu_class_that_cannot_name_a_baseline_is_no_baseline(env, path, hw):
    env.db.execute("UPDATE resources SET hw_class = ? WHERE kind = 'dpu'", (hw,))
    rn, rid = Board(), env.book()
    env.job(rid)
    assert env.tick(rn).tripwire_skipped == 1
    assert rn.runs == [] and env.state(rid) == "released"


def test_the_shipped_baselines_cover_only_the_test_class():
    d = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "deploy", "tripwire")
    assert sorted(f for f in os.listdir(d) if f.endswith(".json")) == ["synthetic-test.json"]


# ---- a check that ran -------------------------------------------------------------------------

def test_a_clean_check_frees_the_setup_and_gets_the_exact_baseline_bytes(env, path):
    rn, rid = Board(), env.book()
    jid = env.job(rid)
    out = env.tick(rn)
    assert env.state(rid) == "released" and out.tripwire_skipped == 0
    with open(path, "rb") as fh:
        assert rn.docs == [fh.read()] and rn.runs == ["check"]
    assert env.steps(jid)[-1] == ("check_tripwire", "ok", "tripwire:ok")
    [detail] = env.audits("cleanup")
    assert detail["tripwire"] == {"hw_class": HW, "baseline_version": 1}
    assert detail["residue"] == []


def test_a_hit_quarantines_and_a_clean_rerun_frees_the_setup(env, path):
    rn = Board()
    rid = env.hit(rn, sudo=2, kmod=1)
    items = ["tripwire:sudo:2", "tripwire:kmod:1"]
    [detail] = env.audits("cleanup")
    assert detail["residue"] == items
    assert detail["reconcile_attempts"] == config.settings.reconcile_attempts
    job = models.jobs_for_reservation(env.db, rid)[-1]
    assert job["error"] == "residue after cleanup: " + ", ".join(items)
    assert ("check_tripwire", "failed", "; ".join(items)) in env.steps(job["id"])
    env.force_clean(rn, rid)                             # still there
    assert env.state(rid) == "quarantined" and env.availability() == "quarantined"
    rn.board = clean_board()
    env.force_clean(rn, rid)
    assert env.state(rid) == "released" and env.availability() == "available"


def test_a_hit_that_the_reconcile_loop_clears_is_clean(env, path):
    class Healing(Board):
        def reconcile(self, res, step):
            self.board = clean_board()
            return super().reconcile(res, step)

    rn, rid = Healing(), env.book()
    rn.plant("boot")
    env.job(rid)
    env.tick(rn)
    assert env.state(rid) == "released" and rn.runs == ["check", "check"]


def test_tripwire_items_are_added_to_what_verify_clean_found(env, path):
    rn = Board(fail=frozenset({"cleanup"}))
    rn.plant("tmp")
    rid = env.book()
    env.job(rid)
    env.tick(rn)
    [detail] = env.audits("cleanup")
    assert detail["residue"][-1] == "tripwire:tmp:1" and len(detail["residue"]) > 1


def test_a_verify_that_could_not_run_skips_the_check_and_is_not_clean(env, path):
    class Down(Board):
        def verify_clean(self, res, step):
            return RunResult(ok=False, error="unreachable")

    rn, rid = Down(), env.book()
    env.job(rid)
    out = env.tick(rn)
    assert rn.runs == [] and out.tripwire_skipped == 0
    assert env.state(rid) == "quarantined"


@pytest.mark.parametrize("kind", ["cleanup", "reconcile"])
def test_the_snapshot_paths_check_after_the_wipe(db, tdir, snap_settings, fake_age, kind,  # noqa: F811
                                                 monkeypatch):
    monkeypatch.setattr(config, "settings",
                        dataclasses.replace(config.settings, tripwire_dir=tdir))
    write(tdir, baseline())
    w = World(db, snap_settings.snapshot_root,
              state="cleaning" if kind == "cleanup" else "quarantined")
    rn = Board()
    rn.plant("ssh")
    jid = models.create_job(db, w.rid, kind)
    engine.tick(db, NOW, rn, SchedConfig())
    assert rn.order[:3] == ["wipe", "verify", "tripwire"]
    detail = json.loads([a for a in models.list_audit_events(db, 50)
                         if a["action"] == kind][0]["detail"])
    assert detail["residue"] == ["tripwire:ssh:1"] and detail["snapshot"] == "saved"
    assert detail["tripwire"] == {"hw_class": HW, "baseline_version": 1}
    assert models.job_by_id(db, jid)["state"] == "failed"
    assert w.res()["state"] == "quarantined"
    rn.board = clean_board()
    models.create_job(db, w.rid, "reconcile")
    engine.tick(db, NOW, rn, SchedConfig())
    assert w.res()["state"] == "released"


# ---- no result is never clean -----------------------------------------------------------------

@pytest.mark.parametrize("broken,code", [
    ((0, b""), "bad_output"),
    ((0, b"tripwire:sudo:1\n" + PLANT.encode()), "bad_output"),
    ((0, b"\xff\xfe"), "bad_output"),
    ((1, b"tripwire:ok\n"), "bad_output"),
    ((255, b""), "bad_output"),
    ((2, b"tripwire:error:bad_baseline\n"), "bad_baseline"),
    ((0, b"tripwire:error:internal\n"), "internal"),
    (None, "no_runner"),
    (dputransport.TransportError("dputransport:timeout"), "dputransport:timeout"),
    (RuntimeError(PLANT), "run_failed"),
], ids=lambda v: v if isinstance(v, str) else "")
def test_a_check_without_a_result_is_not_clean(env, path, caplog, broken, code):
    rn = Board()
    rn.broken = broken
    if broken is None:
        rn.tripwire = None
    rid = env.book()
    jid = env.job(rid)
    with caplog.at_level(logging.DEBUG):
        env.tick(rn)
    assert env.state(rid) == "quarantined" and env.availability() == "quarantined"
    job = models.job_by_id(env.db, jid)
    assert job["error"] == f"residue after cleanup: tripwire: could not verify ({code})"
    assert "tripwire" not in env.audits("cleanup")[0]    # nothing to accept
    assert PLANT not in "\n".join(env.db.iterdump()) + caplog.text


@pytest.mark.parametrize("data,code", [
    (b"not json " + PLANT.encode(), "bad_format"),
    ((json.dumps({"format": "daolab-tripwire/1", "version": 1}) + "\n").encode(), "missing_key")])
def test_a_baseline_that_cannot_be_used_is_not_clean(env, tdir, caplog, data, code):
    with open(os.path.join(tdir, f"synthetic-{HW}.json"), "wb") as fh:
        fh.write(data)
    rn, rid = Board(), env.book()
    jid = env.job(rid)
    env.tick(rn)
    assert env.state(rid) == "quarantined" and rn.runs == []
    assert f"could not verify ({code})" in models.job_by_id(env.db, jid)["error"]
    assert PLANT not in "\n".join(env.db.iterdump()) + caplog.text


def test_a_dangling_or_unreadable_baseline_is_not_no_baseline(env, tdir, monkeypatch):
    os.symlink(os.path.join(tdir, "gone"), os.path.join(tdir, f"synthetic-{HW}.json"))
    with pytest.raises(tripwire.TripwireError, match="unreadable"):
        tripwire.read_baseline(tdir, HW)
    os.unlink(os.path.join(tdir, f"synthetic-{HW}.json"))
    assert tripwire.read_baseline(tdir, HW) is None
    assert tripwire.read_baseline(os.path.join(tdir, "missing-dir"), HW) is None

    def denied(p, *a, **k):
        raise PermissionError(13, "denied", p)

    monkeypatch.setattr(tripwire.os, "lstat", denied)
    with pytest.raises(tripwire.TripwireError, match="unreadable") as e:
        tripwire.read_baseline(tdir, HW)
    assert e.value.__cause__ is None and e.value.__context__ is None


def test_a_production_baseline_wins_over_a_synthetic_one(env, tdir):
    write(tdir, baseline(1))
    assert tripwire.read_baseline(tdir, HW).kind == "synthetic"
    p = write(tdir, baseline(7), f"{HW}.json")
    b = tripwire.read_baseline(tdir, HW)
    assert (b.kind, b.version, b.path) == ("production", 7, p)
    with open(p, "rb") as fh:
        assert b.data == fh.read()
    assert b.sha256 == hashlib.sha256(b.data).hexdigest() == tripwire.load_baseline(p, HW)[1]


# ---- accept -----------------------------------------------------------------------------------

@pytest.mark.parametrize("action", ["tripwire_accept", "tripwire_rebaseline"])
def test_both_actions_need_two_different_admins(env, path, action):
    rn = Board()
    rid = env.hit(rn, sudo=2)
    aid = env.request(action)
    with pytest.raises(approvals.ApprovalServiceError):
        approvals.decide(env.db, aid, env.admin("adm-a"), True, models.utcnow())
    env.force_clean(rn, rid)                             # only pending: nothing is ignored
    assert env.state(rid) == "quarantined" and env.approval(aid)["executed_at"] is None
    env.approve(aid)
    assert env.state(rid) == "quarantined" and env.availability() == "quarantined"   # not yet
    env.force_clean(rn, rid)
    row = env.approval(aid)
    assert env.state(rid) == "released" and env.availability() == "available"
    assert row["executed_at"] and row["decided_by"] != row["requested_by"]


@pytest.mark.parametrize("action", ["tripwire_accept", "tripwire_rebaseline"])
def test_a_rejected_request_does_nothing(env, path, action):
    rn = Board()
    rid = env.hit(rn, sudo=2)
    aid = env.request(action)
    approvals.decide(env.db, aid, env.admin("adm-b"), False, models.utcnow())
    env.force_clean(rn, rid)
    assert env.state(rid) == "quarantined" and env.audits(action) == []
    assert os.listdir(env.dir) == [os.path.basename(path)]


def test_accept_ignores_exactly_that_finding_once(env, path):
    rn = Board()
    rid = env.hit(rn, sudo=2, tmp=1)
    aid = env.approved("tripwire_accept")
    jid = env.force_clean(rn, rid)
    assert env.state(rid) == "released" and env.availability() == "available"
    assert env.audits("tripwire_accept") == [
        {"class": "sudo", "count": 2, "baseline_version": 1},
        {"class": "tmp", "count": 1, "baseline_version": 1}]
    rows = [a for a in models.list_audit_events(env.db, 100) if a["action"] == "tripwire_accept"]
    assert {(a["actor"], a["object_type"], a["object_id"]) for a in rows} == \
        {("engine", "approval", aid)}
    assert env.steps(jid)[-1] == ("check_tripwire", "ok", "tripwire:sudo:2; tripwire:tmp:1")
    nxt = env.book(hour=10)                              # once: the next cleanup reports it
    env.job(nxt)
    env.tick(rn)
    assert env.state(nxt) == "quarantined"
    assert env.audits("cleanup")[-1]["residue"] == ["tripwire:sudo:2", "tripwire:tmp:1"]
    assert len(env.audits("tripwire_accept")) == 2


NO_EFFECT = {"class": None, "count": 0, "baseline_version": 1}


def test_accept_does_not_cover_another_count_or_class(env, path):
    rn = Board()
    rid = env.hit(rn, sudo=2, tmp=1)
    aid = env.approved("tripwire_accept")
    rn.plant("tmp", 1, "more")                           # tmp is now 2
    rn.plant("kmod")
    env.force_clean(rn, rid)
    assert env.state(rid) == "quarantined"
    assert env.audits("reconcile")[-1]["residue"] == ["tripwire:kmod:1", "tripwire:tmp:2"]
    assert env.audits("tripwire_accept") == [
        {"class": "sudo", "count": 2, "baseline_version": 1}]
    assert env.approval(aid)["executed_at"]
    env.force_clean(rn, rid)                             # used up: sudo is reported again
    assert "tripwire:sudo:2" in env.audits("reconcile")[-1]["residue"]


def test_accept_does_not_cover_another_baseline_version(env, path, tdir):
    rn = Board()
    rid = env.hit(rn, sudo=2)
    aid = env.approved("tripwire_accept")
    write(tdir, baseline(2))
    env.force_clean(rn, rid)
    assert env.state(rid) == "quarantined" and env.approval(aid)["executed_at"]
    assert env.audits("tripwire_accept") == [{**NO_EFFECT, "baseline_version": 2}]


@pytest.mark.parametrize("action", ["tripwire_accept", "tripwire_rebaseline"])
def test_an_approval_for_one_reservation_never_hides_anothers_finding(env, path, action):
    """Q-5: the same class, count and version left by another booking is not covered."""
    sid2 = mk_setup(env.db, "tb2", ["wire"], dpu_hw_class=HW)
    rn = Board()
    first = env.hit(rn, sudo=2)
    aid = env.approved(action)
    other = env.book(setup=sid2, hour=10)
    env.job(other)
    env.tick(rn)
    assert env.state(other) == "quarantined" and env.availability(sid2) == "quarantined"
    assert env.approval(aid)["executed_at"]              # the next run for the class used it
    assert env.audits(action) == [NO_EFFECT]
    assert os.listdir(env.dir) == [os.path.basename(path)]
    env.force_clean(rn, first)
    assert env.state(first) == "quarantined"


def test_a_finding_made_after_the_request_is_not_accepted(env, path):
    rn = Board()
    rid = env.hit(rn, sudo=2)
    aid = env.request("tripwire_accept")
    rn.plant("kmod")                                     # what the request never saw
    env.force_clean(rn, rid)
    env.approve(aid)
    env.force_clean(rn, rid)
    assert env.audits("reconcile")[-1]["residue"] == ["tripwire:kmod:1"]
    assert env.state(rid) == "quarantined"


def test_a_clean_run_uses_up_a_stale_approval_so_it_cannot_block_the_class(env, path):
    rn, rid = Board(), env.book()
    aid = env.approved("tripwire_accept")                # no finding at all
    env.job(rid)
    env.tick(rn)
    assert env.state(rid) == "released" and env.approval(aid)["executed_at"]
    assert env.audits("tripwire_accept") == [NO_EFFECT]
    env.request("tripwire_accept")                       # not blocked


def test_other_residue_or_no_result_leaves_the_approval_open(env, path):
    rn = Board()
    rid = env.hit(rn, sudo=2)
    aid = env.approved("tripwire_accept")
    rn.fail = frozenset({"cleanup"})
    env.force_clean(rn, rid)
    rn.fail = frozenset()
    rn.broken = (255, b"")
    env.force_clean(rn, rid)
    assert env.state(rid) == "quarantined" and env.approval(aid)["executed_at"] is None
    rn.broken = None
    env.force_clean(rn, rid)
    assert env.state(rid) == "released"


def test_an_approval_for_another_class_is_left_alone(env, path):
    rn = Board()
    rid = env.hit(rn, sudo=2)
    aid = env.approved("tripwire_accept", "another-class")
    env.force_clean(rn, rid)
    assert env.state(rid) == "quarantined" and env.approval(aid)["executed_at"] is None


def test_an_approval_another_engine_already_executed_ignores_nothing(env, path, monkeypatch):
    rn = Board()
    rid = env.hit(rn, sudo=2)
    aid = env.approved("tripwire_accept")
    real = engine._tripwire_finding

    def raced(db, approval_id, hw_class):
        db.execute("UPDATE admin_approvals SET executed_at = ? WHERE id = ?",
                   (models.utcnow(), approval_id))
        return real(db, approval_id, hw_class)

    monkeypatch.setattr(engine, "_tripwire_finding", raced)
    env.force_clean(rn, rid)
    assert env.state(rid) == "quarantined" and env.audits("tripwire_accept") == []
    assert env.approval(aid)["executed_at"]


# ---- re-baseline ------------------------------------------------------------------------------

def test_rebaseline_writes_the_next_version_keeps_the_old_one_and_checks_again(env, path):
    os.chmod(path, 0o640)
    with open(path, "rb") as fh:
        old = fh.read()
    rn = Board()
    rid = env.hit(rn, sudo=2, kmod=1)
    aid = env.approved("tripwire_rebaseline")
    del rn.runs[:], rn.docs[:]
    env.force_clean(rn, rid)
    assert rn.runs == ["check", "collect", "check"]
    assert json.loads(rn.docs[1]) == {"format": "daolab-tripwire-collect/1",
                                      "ignore": {c: (["tmp/noise-*"] if c == "tmp" else [])
                                                 for c in tripwire.CLASSES}}
    assert env.state(rid) == "released" and env.availability() == "available"
    assert sorted(os.listdir(env.dir)) == [f"synthetic-{HW}.json", f"synthetic-{HW}.v1.json"]
    with open(os.path.join(env.dir, f"synthetic-{HW}.v1.json"), "rb") as fh:
        assert fh.read() == old
    new = tripwire.read_baseline(env.dir, HW)
    assert new.version == 2 and rn.docs[2] == new.data
    assert new.doc["classes"]["tmp"]["ignore"] == ["tmp/noise-*"]
    assert set(new.doc["classes"]["sudo"]["fingerprints"]) == rn.board["sudo"]
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o640
    assert env.audits("tripwire_rebaseline") == [
        {"class": "sudo", "count": 2, "baseline_version": 2},
        {"class": "kmod", "count": 1, "baseline_version": 2}]
    assert env.approval(aid)["executed_at"]
    assert env.audits("reconcile")[-1]["tripwire"] == {"hw_class": HW, "baseline_version": 2}
    nxt = env.book(hour=10)                              # the new baseline stays
    env.job(nxt)
    env.tick(rn)
    assert env.state(nxt) == "released"


def no_write(env, aid, path, old, version=1):
    with open(path, "rb") as fh:
        assert fh.read() == old
    assert os.listdir(env.dir) == [os.path.basename(path)]
    assert env.approval(aid)["executed_at"]
    assert env.audits("tripwire_rebaseline") == [{**NO_EFFECT, "baseline_version": version}]


def test_a_production_baseline_is_never_rebaselined(env, tdir):
    path = write(tdir, baseline(), f"{HW}.json")
    with open(path, "rb") as fh:
        old = fh.read()
    rn = Board()
    rid = env.hit(rn, sudo=2)
    aid = env.approved("tripwire_rebaseline")
    env.force_clean(rn, rid)
    assert env.state(rid) == "quarantined" and "collect" not in rn.runs
    no_write(env, aid, path, old)
    with pytest.raises(tripwire.TripwireError, match="production"):
        tripwire.write_next(tripwire.read_baseline(tdir, HW), baseline(2))


def test_rebaseline_refuses_findings_the_admins_did_not_see(env, path):
    with open(path, "rb") as fh:
        old = fh.read()
    rn = Board()
    rid = env.hit(rn, sudo=2)
    aid = env.approved("tripwire_rebaseline")
    rn.plant("kmod")
    env.force_clean(rn, rid)
    assert env.state(rid) == "quarantined" and "collect" not in rn.runs
    no_write(env, aid, path, old)


def test_rebaseline_refuses_a_collect_that_differs_from_the_check(env, path):
    with open(path, "rb") as fh:
        old = fh.read()
    rn = Board()
    rid = env.hit(rn, sudo=2)
    aid = env.approved("tripwire_rebaseline")
    rn.swap = lambda: rn.plant("sudo", 1, "between")     # changed between check and collect
    env.force_clean(rn, rid)
    assert env.state(rid) == "quarantined"
    no_write(env, aid, path, old)


def test_a_failed_write_changes_nothing_and_leaves_the_approval_open(env, path, monkeypatch):
    with open(path, "rb") as fh:
        old = fh.read()
    rn = Board()
    rid = env.hit(rn, sudo=2)
    aid = env.approved("tripwire_rebaseline")
    real = os.replace

    def broken(src, dst, *a, **k):
        if str(dst) == path:
            raise OSError(28, "No space left", PLANT)
        return real(src, dst, *a, **k)

    monkeypatch.setattr(os, "replace", broken)
    env.force_clean(rn, rid)
    monkeypatch.setattr(os, "replace", real)
    assert env.state(rid) == "quarantined" and env.approval(aid)["executed_at"] is None
    assert env.audits("tripwire_rebaseline") == []
    with open(path, "rb") as fh:
        assert fh.read() == old
    assert not [f for f in os.listdir(env.dir) if f.startswith(".") or f.endswith(".tmp")]
    assert PLANT not in "\n".join(env.db.iterdump())
    env.force_clean(rn, rid)                             # the kept copy of N is already there
    assert env.state(rid) == "released" and tripwire.read_baseline(env.dir, HW).version == 2


def test_an_old_version_is_never_overwritten(env, path, tdir):
    keep = os.path.join(tdir, f"synthetic-{HW}.v1.json")
    with open(keep, "wb") as fh:
        fh.write(b"something else")
    with pytest.raises(tripwire.TripwireError, match="version_kept"):
        tripwire.write_next(tripwire.read_baseline(tdir, HW), baseline(2))
    with open(keep, "rb") as fh:
        assert fh.read() == b"something else"
    assert tripwire.read_baseline(tdir, HW).version == 1


def test_a_baseline_edited_since_it_was_read_is_not_replaced(env, path, tdir):
    b = tripwire.read_baseline(tdir, HW)
    write(tdir, baseline(5))
    with pytest.raises(tripwire.TripwireError, match="changed"):
        tripwire.write_next(b, baseline(2))
    assert tripwire.read_baseline(tdir, HW).version == 5


def test_only_the_next_version_can_be_written(env, path, tdir):
    with pytest.raises(tripwire.TripwireError, match="bad_version"):
        tripwire.write_next(tripwire.read_baseline(tdir, HW), baseline(3))


# ---- safe output --------------------------------------------------------------------------------

def test_only_items_and_fixed_text_reach_the_db_and_the_logs(env, path, caplog):
    caplog.set_level(logging.DEBUG)
    rn = Board()
    rid = env.hit(rn, sudo=2)
    env.approved("tripwire_rebaseline")
    env.force_clean(rn, rid)
    assert env.state(rid) == "released"
    seen = "\n".join(env.db.iterdump()) + caplog.text
    for cls in tripwire.CLASSES:
        assert not any(f in seen for f in rn.board[cls])
    assert env.dir not in seen and PLANT not in seen
    for a in ("tripwire_accept", "tripwire_rebaseline"):
        assert all(set(d) == {"class", "count", "baseline_version"} for d in env.audits(a))


# ---- the Ansible runner's side ------------------------------------------------------------------

class Transport:
    def __init__(self, answer=(0, b"tripwire:ok\n")):
        self.answer, self.calls = answer, []

    def run_root_text(self, script_path, args, stdin, timeout):
        self.calls.append((script_path, list(args), stdin, timeout))
        return self.answer


def ansible(tmp_path, fake, transport, monkeypatch):
    s = dataclasses.replace(config.settings, artifacts_dir=str(tmp_path / "jobs"),
                            internal_secret="", otel_endpoint="")
    rn = AnsibleRunner(s, run=fake)
    monkeypatch.setattr(rn, "transport_for", lambda res: transport)
    return rn


@pytest.mark.parametrize("mode", ["check", "collect"])
def test_the_runner_stages_the_checker_then_streams_the_document(tmp_path, monkeypatch, mode):
    fake, t = FakeRun(), Transport()
    data = (PLANT + "-baseline").encode()
    rn = ansible(tmp_path, fake, t, monkeypatch)
    ctx = {"id": 12, "job_id": 7, "members": [{"name": "dpu-01", "kind": "dpu"}]}
    assert rn.tripwire(ctx, Steps(), mode=mode, data=data) == t.answer
    [kw] = fake.calls
    assert kw["playbook"] == "tripwire_stage.yml"
    assert t.calls == [("/var/lib/daolab/tripwire/daolab-tripwire.py", ["--mode", mode], data,
                        runner.TRIPWIRE_TIMEOUT_SEC)]
    # stdin only: never the job dir, the extra vars or the environment
    assert PLANT not in json.dumps(kw["extravars"]) + json.dumps(kw["envvars"])
    for dirpath, _, files in os.walk(tmp_path):
        for f in files:
            with open(os.path.join(dirpath, f), "rb") as fh:
                assert PLANT.encode() not in fh.read()


def test_a_failed_staging_runs_nothing_on_the_dpu(tmp_path, monkeypatch):
    fake, t = FakeRun(events=[ev("runner_on_failed", "x", res={"msg": "m"})],
                      status="failed", rc=2), Transport()
    rn = ansible(tmp_path, fake, t, monkeypatch)
    with pytest.raises(tripwire.TripwireError, match="stage_failed"):
        rn.tripwire({"id": 12, "job_id": 7}, Steps(), mode="check", data=b"{}")
    assert t.calls == []


def test_an_unknown_mode_is_refused_before_anything_runs(tmp_path, monkeypatch):
    fake, t = FakeRun(), Transport()
    rn = ansible(tmp_path, fake, t, monkeypatch)
    with pytest.raises(ValueError):
        rn.tripwire({"id": 12, "job_id": 7}, Steps(), mode="--root", data=b"{}")
    assert fake.calls == [] and t.calls == []


def test_the_mock_runner_answers_ok_by_default():
    assert MockRunner().tripwire({"id": 1}, Steps(), mode="check", data=b"{}") == \
        (0, b"tripwire:ok\n")
