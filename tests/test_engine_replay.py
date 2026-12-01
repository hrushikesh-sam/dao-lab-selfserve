"""B-111b: the device profile replay inside the engine's restore job (design v1.1 §6, restore
step 4; Q-REPLAY; B-111a's interface).

After the DPU script reports `restored`, and only when hdr.json has a profile:

  another use case, or no owner's sign-off  decided by the engine: `skipped`, the playbook is
                                            not started, the job succeeds (nothing was touched)
  otherwise: step `replay_started` -> rn.replay (profile_replay.yml) -> only then the finish

  applied, skipped (by the script)          the job succeeds
  refused, partial, a failed run, no report
  or one outside the contract               restore_incomplete:<public_id>, the SETUP quarantined
                                            (not the slot's IPs); the home stays restored
  no profile                                no replay, status `none`

Every snapshot_restore audit row has the `replay` status. A job that crashed after
`restore_started` (so also during the replay) is never run again on the DPU.

The mock runner stands in for the playbooks; test_profile_e2e.py runs the real ones.
"""
import dataclasses
import json
import logging
import os
import stat
import types
from datetime import datetime, timedelta, timezone

import pytest

from service import config, engine, models, runner, snapshots
from service.dputransport import TransportError
from service.runner import CLEANUP_STEPS, VERIFY_CLEAN_STEPS, AnsibleRunner, MockRunner, RunResult
from tests.test_engine_restore import (CANARY, RW, Crash, FakeTransport, Rn, _search,  # noqa: F401
                                       audits, db_dump, fake_recipient, rw, settings, steps, tick)
from tests.test_snapshots import BAD_PROFILE_NAMES, World, _dpu_tests, good_profile

REPORT = {"status": "applied", "reason": "ok", "bound": 1, "unsafe": 0, "skipped": 1,
          "mismatch": 0}
PLANT = "PLANTED-b111b"


@pytest.fixture(autouse=True)
def runtime_dir(tmp_path, monkeypatch):
    """The runner's per-run files stay under tmp_path, so the canary search covers them."""
    d = tmp_path / "runtime"
    d.mkdir(mode=0o700)
    monkeypatch.setenv("DAOLAB_RUNTIME_DIR", str(d))


def sign_off(monkeypatch, on):
    monkeypatch.setattr(config, "settings",
                        dataclasses.replace(config.settings, allow_destructive=on))


@pytest.fixture(autouse=True)
def signed_off(settings, monkeypatch):
    """DAOLAB_ALLOW_DESTRUCTIVE is on, except where a test turns it off."""
    sign_off(monkeypatch, True)


def set_profile(rw, profile):
    path = snapshots.paths(rw.s.snapshot_root, rw.w.uid, rw.pid)["hdr"]
    with open(path) as fh:
        hdr = json.load(fh)
    hdr["profile"] = profile
    with open(path, "w") as fh:
        json.dump(hdr, fh)


class Replay(Rn):
    """Rn whose replay records what the job looked like when it ran, then answers `answer`
    (None: MockRunner's own answer)."""

    def __init__(self, db, transport=None, answer=None, **kw):
        super().__init__(FakeTransport() if transport is None else transport, **kw)
        self.db, self.answer, self.seen = db, answer, []

    def replay(self, res, step, *, profile):
        self.order.append("replay")
        job = models.job_by_id(self.db, res["job_id"])
        self.seen.append({"state": job["state"], "steps": steps(job), "profile": profile,
                          "usecase": res["usecase"], "restored": len(self.transport.calls),
                          "audits": len(audits(self.db, "snapshot_restore"))})
        if isinstance(self.answer, BaseException):
            raise self.answer
        if self.answer is not None:
            return self.answer
        return super().replay(res, step, profile=profile)


def run(rw, rn, profile="good"):
    set_profile(rw, good_profile() if profile == "good" else profile)
    rw.ticket()
    jid = rw.job()
    tick(rw.db, rn)
    return rw.jobrow(jid)


def incomplete(rw, job, replay, reason):
    """B-110's Q-5 rule, with the replay in the audit row. The restore itself was complete."""
    assert (job["state"], job["error"]) == (
        "failed", f"residue after restore: restore_incomplete:{rw.pid}")
    assert rw.availability() == "quarantined"
    assert rw.lease_states() == ["leased"] and rw.w.res()["state"] == "active"
    [a] = audits(rw.db, "snapshot_restore")
    assert a == {"job": job["id"], "attempt": job["attempt"], "snapshot_id": rw.sid,
                 "public_id": rw.pid, "status": "partial", "reason": reason, "files": 4,
                 "replay": replay}


# ---- the results that succeed -----------------------------------------------------------------

def test_applied_succeeds_and_only_after_the_replay(rw, fake_recipient):
    rn = Replay(rw.db)
    before = rw.row()
    job = run(rw, rn)
    assert job["state"] == "succeeded", job["error"]
    assert rn.order == ["stage", "replay"]
    [seen] = rn.seen
    assert (seen["state"], seen["restored"], seen["audits"]) == ("running", 1, 0)
    assert seen["steps"][-2:] == ["restore_started", "replay_started"]
    assert seen["profile"] == good_profile() and seen["usecase"] == "uc"
    assert steps(job)[-1] == "replay_profile"
    [a] = audits(rw.db, "snapshot_restore")
    assert a == {"job": job["id"], "attempt": 1, "snapshot_id": rw.sid, "public_id": rw.pid,
                 "status": "restored", "reason": "ok", "files": 4, "replay": "applied"}
    assert rw.availability() == "available" and rw.row() == before


def test_a_skip_reported_by_the_script_succeeds_too(rw, fake_recipient):
    """The engine checks the use case first; the script's own check stays a second layer."""
    rn = Replay(rw.db, answer=(OK, _report("skipped", "usecase_differs")))
    job = run(rw, rn)
    assert job["state"] == "succeeded", job["error"]
    assert len(rn.seen) == 1
    [a] = audits(rw.db, "snapshot_restore")
    assert (a["status"], a["reason"], a["replay"]) == ("restored", "replay:usecase_differs",
                                                       "skipped")
    assert rw.availability() == "available"


@pytest.mark.parametrize("usecase,allowed,reason", [
    ("vpp", True, "replay:usecase_differs"),
    ("uc", False, "replay:replay_not_allowed"),
    ("vpp", False, "replay:usecase_differs"),
], ids=["usecase", "not-allowed", "both"])
@pytest.mark.parametrize("backend", ["ansible", "mock", "no-replay"])
def test_the_engine_skips_a_replay_it_must_not_run(rw, fake_recipient, monkeypatch, backend,
                                                   usecase, allowed, reason):
    """Nothing was touched, so nothing is quarantined (the booking's use case is "uc")."""
    sign_off(monkeypatch, allowed)
    fake = FakeRun({"snapshot_stage.yml": {"staged": True, "owner_uid": os.getuid()}})
    if backend == "ansible":
        rn = real_runner(rw, fake, FakeTransport(), allow_destructive=allowed)
    else:
        rn = Replay(rw.db)
        if backend == "no-replay":
            rn.replay = None
    before = rw.row()
    job = run(rw, rn, good_profile(usecase=usecase))
    assert (job["state"], job["error"]) == ("succeeded", None)
    if backend == "ansible":                                   # the playbook never started
        assert [k["playbook"] for k in fake.calls] == ["snapshot_stage.yml"]
        assert fake.files == []
    else:
        assert rn.seen == [] and rn.order == ["stage"]
    assert "restore_started" in steps(job) and "replay_started" not in steps(job)
    [a] = audits(rw.db, "snapshot_restore")
    assert a == {"job": job["id"], "attempt": 1, "snapshot_id": rw.sid, "public_id": rw.pid,
                 "status": "restored", "reason": reason, "files": 4, "replay": "skipped"}
    assert "restore_incomplete" not in db_dump(rw.db)           # no residue
    assert rw.availability() == "available" and rw.lease_states() == ["leased"]
    assert rw.w.res()["state"] == "active" and rw.row() == before


def test_no_profile_means_no_replay(rw, fake_recipient):
    rn = Replay(rw.db, answer=AssertionError("replay called without a profile"))
    job = run(rw, rn, None)
    assert job["state"] == "succeeded", job["error"]
    assert rn.seen == [] and "replay_started" not in steps(job)
    assert audits(rw.db, "snapshot_restore")[0]["replay"] == "none"


# ---- the results that quarantine --------------------------------------------------------------

def _report(status, reason, **over):
    return {**REPORT, "status": status, "reason": reason, "bound": 0, **over}


OK, BAD = RunResult(ok=True), RunResult(ok=False, error=PLANT)


@pytest.mark.parametrize("answer,replay,reason", [
    ((BAD, _report("refused", "hugepages_missing")), "refused", "replay:hugepages_missing"),
    ((BAD, _report("partial", "unsafe_device", unsafe=1)), "partial", "replay:unsafe_device"),
    ((BAD, _report("partial", "readback_mismatch", mismatch=1)), "partial",
     "replay:readback_mismatch"),
    ((OK, _report("partial", "device_busy", mismatch=1)), "partial", "replay:device_busy"),
    ((BAD, None), "failed", "replay:run_failed"),
    ((BAD, REPORT), "failed", "replay:run_failed"),              # applied, but the run failed
    ((BAD, _report("skipped", "usecase_differs")), "failed", "replay:run_failed"),
    (OSError(PLANT), "failed", "replay:run_failed"),
    (None, "failed", "replay:run_failed"),                       # not a pair at all
    ((OK, None), "bad_report", "replay:bad_report"),
], ids=["refused", "partial-unsafe", "partial-readback", "partial-run-ok", "run-failed",
        "applied-run-failed", "skipped-run-failed", "raised", "not-a-pair", "no-report"])
def test_any_other_result_is_restore_incomplete(rw, fake_recipient, caplog, answer, replay,
                                                reason):
    class NotAPair(Replay):
        def replay(self, res, step, *, profile):
            self.seen.append(profile)
            return None
    rn = NotAPair(rw.db) if answer is None else Replay(rw.db, answer=answer)
    before = rw.row()
    job = run(rw, rn)
    incomplete(rw, job, replay, reason)
    assert len(rn.seen) == 1 and len(rn.transport.calls) == 1
    assert "unstage" not in rn.order and rw.row() == before
    assert PLANT not in db_dump(rw.db) and PLANT not in caplog.text   # fixed codes only


@pytest.mark.parametrize("report", [
    [], "applied", {}, {**REPORT, "extra": 1},
    {k: v for k, v in REPORT.items() if k != "mismatch"},
    dict(reversed(REPORT.items())),
    _report("done", "ok"), _report("partial", PLANT), _report("partial", ["ok"]),
    _report("applied", "unsafe_device"), _report("partial", "ok"),
    _report("refused", "usecase_differs"), _report("skipped", "ok"),
    {**REPORT, "unsafe": 1}, {**REPORT, "mismatch": 1},
    {**REPORT, "bound": True}, {**REPORT, "bound": -1}, {**REPORT, "bound": "1"},
], ids=["list", "text", "empty", "extra", "missing", "order", "status", "reason", "reason-type",
        "applied-reason", "partial-ok", "refused-skip", "skipped-ok", "applied-unsafe",
        "applied-mismatch", "bool", "negative", "count-text"])
def test_a_report_outside_the_contract_is_restore_incomplete(rw, fake_recipient, report):
    job = run(rw, Replay(rw.db, answer=(OK, report)))
    incomplete(rw, job, "bad_report", "replay:bad_report")
    assert PLANT not in db_dump(rw.db)


def test_a_runner_without_replay_is_restore_incomplete(rw, fake_recipient):
    class NoReplay(Rn):
        replay = None
    job = run(rw, NoReplay(FakeTransport()))
    incomplete(rw, job, "failed", "replay:no_runner")


def test_a_maintenance_flag_is_left_alone(rw, fake_recipient):
    models.set_setup_availability(rw.db, rw.w.sid, "maintenance")
    job = run(rw, Replay(rw.db, answer=(BAD, _report("partial", "device_busy", mismatch=1))))
    assert job["state"] == "failed" and rw.availability() == "maintenance"


def test_the_replay_reasons_are_the_scripts():
    script = _dpu_tests().load_module()
    assert runner.REPLAY_REASONS == script.REPLAY_REASONS
    assert list(runner.REPLAY_KEYS) == _dpu_tests().REPLAY_KEYS


# ---- when the replay must not run -------------------------------------------------------------

@pytest.mark.parametrize("transport", [
    FakeTransport((1, {"status": "refused", "reason": "home_not_empty", "files": 0})),
    FakeTransport((1, {"status": "partial", "reason": "tar_failed", "files": 1})),
    FakeTransport((1, {"status": "restored", "reason": "ok", "files": 4})),    # rc disagrees
    FakeTransport(raise_=TransportError("dputransport:timeout")),
], ids=["refused", "partial", "rc", "transport"])
def test_only_a_restored_home_is_followed_by_a_replay(rw, fake_recipient, transport):
    transport.calls.clear()
    rn = Replay(rw.db, transport)
    job = run(rw, rn)
    assert job["state"] == "failed" and rn.seen == []
    assert "replay_started" not in steps(job)
    assert audits(rw.db, "snapshot_restore")[0]["replay"] == "none"


@pytest.mark.parametrize("name", BAD_PROFILE_NAMES)
def test_a_bad_profile_in_hdr_json_is_refused_before_the_ticket(rw, fake_recipient, name):
    rn = Replay(rw.db)
    job = run(rw, rn, _dpu_tests().BAD_PROFILES[name])
    assert (job["state"], job["error"]) == ("failed", "restore:bad_header")
    assert rn.order == [] and rn.transport.calls == [] and len(rw.ticket_files()) == 1
    assert rw.availability() == "available"


# ---- crash safety -----------------------------------------------------------------------------

@pytest.mark.parametrize("where,replay", [("restore", "none"), ("replay", "interrupted")])
def test_a_crash_after_the_dpu_run_started_never_reaches_the_dpu_again(rw, fake_recipient,
                                                                       where, replay):
    rn = Replay(rw.db)
    if where == "restore":
        rn.transport.raise_ = Crash()
    else:
        rn.answer = Crash()
    set_profile(rw, good_profile())
    rw.ticket()
    jid = rw.job()
    with pytest.raises(Crash):
        tick(rw.db, rn)
    j = rw.jobrow(jid)
    assert j["state"] == "running" and audits(rw.db, "snapshot_restore") == []
    assert ("replay_started" in steps(j)) is (where == "replay")
    order, replays = list(rn.order), len(rn.seen)
    rn.transport.raise_ = rn.answer = None                     # the engine comes back
    tick(rw.db, rn, now=datetime.now(timezone.utc) + timedelta(hours=2))
    j = rw.jobrow(jid)
    assert (j["state"], j["error"]) == (
        "failed", f"residue after restore: restore_incomplete:{rw.pid}")
    assert rn.order == order and len(rn.seen) == replays and len(rn.transport.calls) == 1
    assert rw.availability() == "quarantined" and rw.lease_states() == ["leased"]
    [a] = audits(rw.db, "snapshot_restore")
    assert (a["status"], a["reason"], a["replay"]) == ("partial", "replayed", replay)


# ---- flag-off parity --------------------------------------------------------------------------

class NoReplayEver(MockRunner):
    def replay(self, *a, **k):
        raise AssertionError("replay called")


def test_flag_off_cleanup_and_restore_never_replay(db, settings, fake_recipient):
    rw = RW(db, settings, enabled=0)
    set_profile(rw, good_profile())
    rw.ticket()
    jid = rw.job()
    rn = NoReplayEver()
    rn.transport = FakeTransport()
    tick(db, rn)
    assert rw.jobrow(jid)["error"] == "restore:snapshots_off" and rn.transport.calls == []
    assert audits(db, "snapshot_restore") == []
    models.transition_reservation(db, rw.w.rid, "cleaning", from_state="active")
    cid = models.create_job(db, rw.w.rid, "cleanup")
    tick(db, rn)
    assert rw.w.res()["state"] == "released" and rn.captured == []
    assert steps(rw.jobrow(cid)) == list(CLEANUP_STEPS) + list(VERIFY_CLEAN_STEPS)


@pytest.mark.parametrize("enabled", [False, True])
def test_the_mock_reports_a_profile_only_for_an_enabled_setup(tmp_path, enabled):
    pid = "0123456789abcdef0123456789abcdef"
    rn = MockRunner()
    rn.profile = good_profile()
    res = {"id": 1, **({"snapshot_enabled": True} if enabled else {})}
    _, report = rn.capture(res, lambda *a, **k: None, recipient="age1" + "q" * 58,
                           public_id=pid, cap_bytes=1, fetch_to=str(tmp_path / f"{pid}.age.part"))
    assert list(report) == [*snapshots.REPORT_KEYS, *(["profile"] if enabled else [])]
    assert report.get("profile") == (good_profile() if enabled else None)


def test_the_profile_of_a_cleanup_is_the_one_a_later_restore_replays(db, settings,
                                                                     monkeypatch):
    """The controller's whole path with the mock: capture -> hdr.json -> the restore's header."""
    from service import agecli
    from tests.test_snapshots import FAKE_S, S_RECIPIENT
    monkeypatch.setattr(agecli, "keygen", lambda: (FAKE_S, S_RECIPIENT))
    monkeypatch.setattr(agecli, "encrypt_to", lambda r, d: b"wrapped")
    w = World(db, settings.snapshot_root)
    rn = MockRunner()
    rn.profile = good_profile()
    models.create_job(db, w.rid, "cleanup")
    tick(db, rn)
    [row] = w.rows()
    path = snapshots.paths(w.root, w.uid, row["public_id"])["hdr"]
    ctx = models.reservation_context(db, w.rid)
    assert engine._restore_header(path, row, ctx)["profile"] == good_profile()


# ---- AnsibleRunner ----------------------------------------------------------------------------

class FakeRun:
    """ansible_runner.run: records the call and the profile file as the playbook would see it."""

    def __init__(self, outputs=None, rc=0):
        self.outputs, self.rc, self.calls, self.files = outputs or {}, rc, [], []

    def __call__(self, **kw):
        self.calls.append(kw)
        ev = kw["extravars"]
        path = ev.get("daolab_profile_file")
        if path is not None:
            with open(path) as fh:
                self.files.append((path, stat.S_IMODE(os.lstat(path).st_mode), json.load(fh)))
        out = self.outputs.get(kw["playbook"])
        if out is not None:
            with open(ev["daolab_output_file"], "w") as fh:
                json.dump(out, fh)
        return types.SimpleNamespace(status="successful" if self.rc == 0 else "failed",
                                     rc=self.rc)


def real_runner(rw, fake, transport, **over):
    """The real AnsibleRunner: `fake` is ansible_runner.run, `transport` reaches the DPU."""
    class Real(AnsibleRunner):
        def transport_for(self, res):
            return transport

        def tagged_vms(self):
            return []
    return Real(dataclasses.replace(rw.s, internal_secret="", **over), run=fake)


def _ctx(rw, **over):
    return {**models.reservation_context(rw.db, rw.w.rid), "job_id": 99, "job_created_at": "x",
            **over}


@pytest.mark.parametrize("sign_off", [True, False])
def test_the_replay_gets_the_profile_as_a_file_and_the_deploys_sign_off(rw, sign_off):
    s = dataclasses.replace(rw.s, allow_destructive=sign_off, internal_secret="")
    fake = FakeRun({"profile_replay.yml": REPORT})
    ar = AnsibleRunner(s, run=fake)
    ctx = _ctx(rw)
    profile = good_profile(usecase="marker-" + "b111b")
    result, report = ar.replay(ctx, lambda *a, **k: None, profile=profile)
    assert result.ok and report == REPORT
    [kw], [(path, mode, sent)] = fake.calls, fake.files
    assert kw["playbook"] == "profile_replay.yml"
    assert (mode, sent) == (0o600, profile) and not os.path.lexists(path)
    ev = kw["extravars"]
    assert set(ev) - set(ar.extravars(ctx)) == {"daolab_output_file", "daolab_profile_file"}
    assert ev["usecase"] == "uc"                                # the booking's, from the DB
    ar.deploy(ctx, lambda *a, **k: None)
    deploy = fake.calls[-1]
    assert deploy["playbook"] == "deploy.yml"
    assert ev["allow_destructive_changes"] is sign_off
    assert deploy["extravars"]["allow_destructive_changes"] is sign_off
    assert "marker-b111b" not in json.dumps([ev, kw["envvars"]])
    assert _search(s.artifacts_dir, b"marker-b111b") == []      # no copy in the job dir


def test_the_profile_file_goes_even_when_the_run_raises(rw):
    paths = []

    def boom(**kw):
        paths.append(kw["extravars"]["daolab_profile_file"])
        raise OSError("no ansible")
    with pytest.raises(OSError):
        AnsibleRunner(rw.s, run=boom).replay(_ctx(rw), lambda *a, **k: None,
                                             profile=good_profile())
    assert len(paths) == 1 and not os.path.lexists(paths[0])


@pytest.mark.parametrize("enabled", [False, True])
def test_only_the_capture_of_an_enabled_setup_turns_the_profile_on(rw, tmp_path, enabled):
    fake = FakeRun()
    ar = AnsibleRunner(rw.s, run=fake)
    ctx = _ctx(rw, **({"snapshot_enabled": True} if enabled else {}))
    ar.capture(ctx, lambda *a, **k: None, recipient="age1" + "q" * 58, public_id=rw.pid,
               cap_bytes=1, fetch_to=str(tmp_path / f"{rw.pid}.age.part"))
    ev = fake.calls[-1]["extravars"]
    assert (ev.get("daolab_profile_enabled") is True) is enabled
    assert ("daolab_profile_enabled" in ev) is enabled
    for call in (ar.cleanup, ar.verify_clean, ar.reconcile, ar.deploy):
        call(ctx, lambda *a, **k: None)
        assert "daolab_profile_enabled" not in fake.calls[-1]["extravars"]


# ---- rule 8: the canary -------------------------------------------------------------------------

@pytest.mark.parametrize("report,state", [(REPORT, "succeeded"),
                                          (_report("partial", "device_busy", mismatch=1),
                                           "failed")], ids=["applied", "partial"])
def test_canary_s_is_nowhere_in_a_restore_with_a_replay(rw, fake_recipient, caplog, tmp_path,
                                                        report, state):
    caplog.set_level(logging.DEBUG)
    fake = FakeRun({"snapshot_stage.yml": {"staged": True, "owner_uid": os.getuid()},
                    "profile_replay.yml": report})
    transport = FakeTransport()
    job = run(rw, real_runner(rw, fake, transport, allow_destructive=True))
    assert job["state"] == state, job["error"]
    assert [k["playbook"] for k in fake.calls] == ["snapshot_stage.yml", "profile_replay.yml"]
    assert transport.calls[0]["stdin"].strip() == CANARY       # S did travel, on stdin only
    text = CANARY.decode()
    where = {"run": json.dumps(fake.calls, default=str),      # argv, extravars, env of the runs
             "profile": json.dumps(fake.files),
             "transport argv": json.dumps(transport.calls[0]["args"]), "log": caplog.text,
             "db": db_dump(rw.db), "environ": json.dumps(dict(os.environ))}
    assert [k for k, v in where.items() if text in v] == []
    assert os.path.isdir(rw.s.artifacts_dir) and _search(str(tmp_path), CANARY) == []
