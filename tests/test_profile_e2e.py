"""B-111b: the device profile end to end, with the real playbooks, the real DPU scripts and the
real age, on a fake sysfs:

  cleanup job: snapshot_capture.yml records the profile -> hdr.json -> the apps cleanup gives
  the board back -> home_wipe.yml -> verify_clean.yml
  restore job in a later booking: snapshot_stage.yml -> daolab-restore.py (LocalTransport) ->
  profile_replay.yml -> read back -> only then succeeded

Without the owner's sign-off, the same restore succeeds and the replay never starts; called
directly, profile_replay.yml still refuses and writes nothing.

The engine and AnsibleRunner are the real ones; only ansible_runner.run is replaced, by the Lab
harness (tests/test_playbooks.py: local connection, fakes on PATH, path prefixes, become off).
The board is tests/dpu/test_profile.py's, with a thread as its kernel. Nothing outside tmp_path.
"""
import dataclasses
import json
import os
import subprocess
import sys
import types

import pytest

from service import agecli, config, engine, hostcheck, models, snapshots, tickets
from service.dputransport import LocalTransport
from service.runner import AnsibleRunner, RunResult
from tests.conftest import T, mk_res
from tests.test_engine_restore import FAR, _search, audits, db_dump, steps, tick
from tests.test_engine_snapshot import _age_tool, _identity
from tests.test_playbooks import ANSIBLE, REPO, Lab
from tests.test_playbooks_profile import (RPM_B, Board, canonical_sha, dev, inventory_vars,
                                          kernel, prof)
from tests.test_playbooks_snapshot import Snap, names
from tests.test_snapshots import World, mk_key

pytestmark = [pytest.mark.requires_age,
              pytest.mark.skipif(not ANSIBLE, reason="ansible-playbook not installed "
                                                     "(pip install -e .[ansible])")]


class Runner(AnsibleRunner):
    """The real runner, its playbooks run through the Lab. The apps cleanup (covered by
    test_playbooks.py) is what matters here: it gives the port and the pages back."""
    reconcile = None

    def __init__(self, s, e2e):
        super().__init__(s, run=e2e.through_the_lab)
        self.e2e = e2e

    def cleanup(self, res, step):
        self.e2e.board.bind(RPM_B, "rvu_nicpf")
        self.e2e.board.pages(524288, 2)
        return RunResult(ok=True)

    def transport_for(self, res):
        return self.e2e.transport


class E2E:
    def __init__(self, db, tmp_path, monkeypatch):
        self.db, self.tmp = db, tmp_path
        (tmp_path / "lab").mkdir()
        self.lab = Lab(tmp_path / "lab")
        self.snap = Snap(self.lab)
        self.snap.link_age()
        self.board = Board(tmp_path / "board")
        (self.snap.root / "run").mkdir()
        self.marker = self.snap.root / "run" / "daolab" / "profile-applied"
        bindir = self.snap.root / "usr" / "local" / "bin"
        bindir.mkdir(parents=True)
        os.symlink(_age_tool("DAOLAB_AGE_BIN", "age"), bindir / "age")
        (tmp_path / "runtime").mkdir(mode=0o700)         # the runner's per-run files
        monkeypatch.setenv("DAOLAB_RUNTIME_DIR", str(tmp_path / "runtime"))
        tdir = tmp_path / "tickets"
        tdir.mkdir(mode=0o700)
        os.chmod(tdir, 0o700)
        mi = tmp_path / "mountinfo"
        mi.write_text(f"30 1 0:40 / {tmp_path} rw,nosuid - tmpfs tmpfs rw\n")
        monkeypatch.setattr(engine, "TICKET_MOUNTINFO", str(mi))
        monkeypatch.setattr(hostcheck, "require_safe_swap", lambda *a, **k: None)
        dpu_mounts = tmp_path / "dpu-mountinfo"
        dpu_mounts.write_text("22 1 8:2 / / rw - ext4 /dev/sda2 rw\n")
        self.transport = LocalTransport(
            prefix=str(self.snap.root), python=sys.executable,
            extra_args=["--test-nonroot", "--mountinfo", str(dpu_mounts)])
        self.s = dataclasses.replace(
            config.settings, snapshot_root=str(tmp_path / "snaps"), ticket_dir=str(tdir),
            snapshot_cap_bytes=1 << 20, artifacts_dir=str(tmp_path / "jobs"),
            internal_secret="", deploy_vms=False, allow_destructive=True,
            restore_timeout_sec=600, playbooks_dir=os.path.join(REPO, "playbooks"),
            age_bin=_age_tool("DAOLAB_AGE_BIN", "age"),
            age_keygen_bin=_age_tool("DAOLAB_AGE_KEYGEN_BIN", "age-keygen"))
        monkeypatch.setattr(config, "settings", self.s)
        self.ran = []                       # (playbook, extra vars, envvars), as the runner sent
        self.owner = tmp_path / "owner.txt"
        rcpt = _identity(self.owner)
        self.w = World(db, self.s.snapshot_root, key=False)
        db.execute("UPDATE usecases SET name = 'vpp' WHERE id = ?", (self.w.uc,))
        self.w.key_id = mk_key(db, self.w.uid, self.w.admin, rcpt=rcpt)

    def through_the_lab(self, **kw):
        self.ran.append((kw["playbook"], dict(kw["extravars"]), dict(kw["envvars"])))
        ev = {k: v for k, v in kw["extravars"].items()
              if k not in ("daolab_members", "daolab_vms", "daolab_leases")}
        board = {"daolab_sysfs": str(self.board.sys), "daolab_procfs": str(self.board.proc),
                 "daolab_vfio_dir": str(self.board.vfio), **inventory_vars()}
        with kernel(self.board):
            rc = self.lab.run(kw["playbook"], **{**ev, **board, **self.snap.common()})
        return types.SimpleNamespace(status="successful" if rc == 0 else "failed", rc=rc)

    def save(self):
        """A slot that used the board, then its cleanup job. Returns (row, paths, hdr.json)."""
        (self.snap.home / "notes.txt").write_text("my work\n")
        (self.snap.home / "proj").mkdir()
        (self.snap.home / "proj" / "main.c").write_text("int main(){}\n")
        self.board.bind(RPM_B, "vfio-pci")
        self.board.pages(524288, 4)
        models.create_job(self.db, self.w.rid, "cleanup")
        tick(self.db, Runner(self.s, self))
        assert self.w.res()["state"] == "released", self.lab.stdout[-3000:]
        [row] = self.w.rows()
        p = snapshots.paths(self.s.snapshot_root, self.w.uid, row["public_id"])
        with open(p["hdr"]) as fh:
            return row, p, json.load(fh)

    def restore(self, row, p):
        """The owner's next booking restores it. Returns (the job, S as the owner unsealed it)."""
        rid = mk_res(self.db, self.w.sid, self.w.uc, T(10), T(12), state="active",
                     user_id=self.w.uid)
        self.db.execute("UPDATE reservations SET end_at = ? WHERE id = ?", (FAR, rid))
        s = agecli.decrypt_file(self.owner.read_bytes(), p["key"]).strip()
        tickets.write(self.w.uid, row["public_id"], s, mountinfo=engine.TICKET_MOUNTINFO)
        jid = models.create_job(self.db, rid, "restore", snapshot_id=row["id"])
        tick(self.db, Runner(self.s, self))
        return models.job_by_id(self.db, jid), s

    def availability(self):
        return self.db.execute("SELECT availability FROM setups WHERE id = ?",
                               (self.w.sid,)).fetchone()[0]


@pytest.fixture
def e2e(db, tmp_path, monkeypatch):
    return E2E(db, tmp_path, monkeypatch)


def _leaks(e2e, s, caplog):
    """Where S (bytes) shows up, by name only. The message never holds the value."""
    text = s.decode()
    [call] = e2e.transport.calls
    where = {"extravars or env": json.dumps(e2e.ran, default=str), "log": caplog.text,
             "db": db_dump(e2e.db), "ansible output": e2e.lab.stdout,
             "transport argv or env": json.dumps([call["argv"], call["env"]]),
             "environ": json.dumps(dict(os.environ))}
    return [k for k, v in where.items() if text in v] + _search(str(e2e.tmp), s)


def test_capture_then_restore_then_replay_applied_and_read_back(e2e, caplog):
    caplog.set_level("DEBUG")
    row, p, hdr = e2e.save()
    profile = hdr["profile"]
    assert snapshots.profile_ok(profile)
    assert (profile["usecase"], profile["hw_class"]) == ("vpp", "c")
    assert {d["role"]: d["driver"] for d in profile["devices"]}["rpm_pf_b"] == "vfio-pci"
    assert profile["hugepages"] == {"2048": 0, "524288": 4}
    assert names(e2e.snap.home) == names(e2e.snap.skel)            # wiped
    assert (e2e.board.driver(RPM_B), e2e.board.nr()) == ("rvu_nicpf", 2)   # given back
    assert not e2e.marker.exists()

    job, s = e2e.restore(row, p)
    assert job["state"] == "succeeded", (job["error"], e2e.lab.stdout[-3000:])
    assert (e2e.snap.home / "notes.txt").read_text() == "my work\n"
    assert (e2e.snap.home / "proj" / "main.c").exists()
    assert (e2e.board.driver(RPM_B), e2e.board.nr()) == ("vfio-pci", 4)
    assert e2e.marker.read_text() == canonical_sha(profile) + "\n"
    assert os.listdir(e2e.snap.root / "var" / "lib" / "daolab" / "profile") == []
    assert [r[0] for r in e2e.ran][-2:] == ["snapshot_stage.yml", "profile_replay.yml"]
    with open(e2e.ran[-1][1]["daolab_output_file"]) as fh:
        assert json.load(fh) == {"status": "applied", "reason": "ok", "bound": 1, "unsafe": 0,
                                 "skipped": 3, "mismatch": 0}
    assert not os.path.lexists(e2e.ran[-1][1]["daolab_profile_file"])
    assert steps(job).index("replay_started") > steps(job).index("restore_started")
    a = audits(e2e.db, "snapshot_restore")[-1]
    assert (a["status"], a["reason"], a["replay"]) == ("restored", "ok", "applied")
    assert a["files"] == len(names(e2e.snap.home)) == 5    # members: 2 from skel, 2 files, 1 dir
    assert e2e.availability() == "available"
    assert e2e.transport.calls[0]["stdin"].strip() == s
    assert _leaks(e2e, s, caplog) == []


def test_without_the_sign_off_the_restore_succeeds_and_the_replay_never_starts(
        e2e, caplog, monkeypatch):
    """DAOLAB_ALLOW_DESTRUCTIVE off: the engine skips the replay. Nothing was touched, so the
    setup stays available."""
    caplog.set_level("DEBUG")
    row, p, hdr = e2e.save()
    assert hdr["profile"] is not None
    e2e.s = dataclasses.replace(e2e.s, allow_destructive=False)
    monkeypatch.setattr(config, "settings", e2e.s)
    before = e2e.board.snapshot()
    job, s = e2e.restore(row, p)
    assert (job["state"], job["error"]) == ("succeeded", None), e2e.lab.stdout[-3000:]
    assert e2e.ran[-1][0] == "snapshot_stage.yml"
    assert "profile_replay.yml" not in [r[0] for r in e2e.ran]
    assert (e2e.snap.home / "notes.txt").read_text() == "my work\n"
    assert e2e.board.snapshot() == before and not e2e.marker.exists()
    a = audits(e2e.db, "snapshot_restore")[-1]
    assert (a["status"], a["reason"], a["replay"]) == ("restored", "replay:replay_not_allowed",
                                                       "skipped")
    assert e2e.availability() == "available"
    assert _leaks(e2e, s, caplog) == []


def test_the_playbook_itself_still_refuses_without_the_sign_off(e2e):
    """The second layer, below the engine's check: called anyway, profile_replay.yml refuses
    with its fixed message before it writes anything."""
    s = dataclasses.replace(e2e.s, allow_destructive=False)
    before = e2e.board.snapshot()
    ctx = {**models.reservation_context(e2e.db, e2e.w.rid), "job_id": 99, "job_created_at": "x"}
    result, report = Runner(s, e2e).replay(
        ctx, lambda *a, **k: None, profile=prof(dev("rpm_pf_b", "vfio-pci"), hw_class="c"))
    assert not result.ok and report is None                        # refused before any report
    [(playbook, ev, _)] = e2e.ran
    assert playbook == "profile_replay.yml" and ev["allow_destructive_changes"] is False
    assert "profile replay: needs the owner's sign-off (DAOLAB_ALLOW_DESTRUCTIVE)" \
        in e2e.lab.stdout
    assert e2e.board.snapshot() == before and not e2e.marker.exists()
    assert not (e2e.snap.root / "var" / "lib" / "daolab" / "profile").exists()
    assert not os.path.lexists(ev["daolab_profile_file"])
