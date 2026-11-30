"""B-112b-2: how the tripwire checker reaches the DPU and gives its answer back.

  tripwire_stage.yml        (real ansible-playbook on the fake lab) removes whatever is at
                            /var/lib/daolab/tripwire, makes it again 0700, copies the checker
                            0600 and compares its sha256 with the controller's file. Fixed
                            failure text only. The baseline never goes through Ansible.
  run_root_text             dputransport's raw-output method: the same checks as run_root, no
                            report format, at most MAX_TEXT bytes of stdout, nothing but the rc
                            in the logs. run_root (the restore) is unchanged.
  the real checker          staged and run through LocalTransport on a fake board (--root,
                            --proc), and the same through the engine, quarantine to re-baseline.

Nothing here runs ssh or touches this machine's real paths: the DPU is a directory under
tmp_path. The fake board is the one tests/dpu/test_tripwire.py builds.
"""
import dataclasses
import hashlib
import json
import logging
import os
import shutil
import stat
import subprocess
import sys
import time

import pytest

from service import approvals, config, dputransport, engine, models, tripwire
from service.dputransport import LocalTransport, SshTransport, TransportError
from service.runner import DPU_TRIPWIRE_SCRIPT, MockRunner
from service.scheduler import SchedConfig
from tests.conftest import NOW, T, mk_res, mk_setup, mk_usecase, mk_user
from tests.test_playbooks import ANSIBLE, REPO, Lab
from tests.test_tripwire import dpu

needs_ansible = pytest.mark.skipif(not ANSIBLE, reason="ansible-playbook not installed "
                                                       "(pip install -e .[ansible])")
CHECKER = os.path.join(REPO, "playbooks", "files", "daolab-tripwire.py")
PLANT = "zq7plant"
ARGS = ["--mode", "check"]


# ============================================================================================
# tripwire_stage.yml
# ============================================================================================
@pytest.fixture
def lab(tmp_path):
    return Lab(tmp_path)


def stage(lab, **over):
    assert os.path.isfile(os.path.join(REPO, "playbooks", "tripwire_stage.yml")), \
        "playbooks/tripwire_stage.yml is not written yet"
    root = lab.dir / "root"
    ev = {"daolab_dpu_root": str(root), "ansible_become": False,
          "ansible_remote_tmp": str(lab.dir / "ansible-remote-tmp")}
    ev.update(over)
    return lab.run("tripwire_stage.yml", **ev), root / "var" / "lib" / "daolab" / "tripwire"


def mode(p):
    return stat.S_IMODE(os.lstat(p).st_mode)


def checker_bytes():
    with open(CHECKER, "rb") as fh:
        return fh.read()


@needs_ansible
def test_staging_puts_the_checker_root_only_and_can_run_again(lab):
    for _ in range(2):
        rc, d = stage(lab)
        assert rc == 0, lab.stdout[-3000:]
        assert mode(d) == 0o700 and os.listdir(d) == ["daolab-tripwire.py"]
        assert (d / "daolab-tripwire.py").read_bytes() == checker_bytes()
        assert mode(d / "daolab-tripwire.py") == 0o600
        (d / "daolab-tripwire.py").write_text("tampered\n")       # the next staging replaces it
        (d / "left").write_text("x")
    assert "step: " not in lab.stdout                             # no extra job step


@needs_ansible
def test_a_link_planted_at_the_staging_dir_goes_and_its_target_stays(lab):
    precious = lab.dir / "precious"
    precious.mkdir()
    (precious / "daolab-tripwire.py").write_text("keep\n")
    parent = lab.dir / "root" / "var" / "lib" / "daolab"
    parent.mkdir(parents=True)
    (parent / "tripwire").symlink_to(precious)
    rc, d = stage(lab)
    assert rc == 0, lab.stdout[-3000:]
    assert not d.is_symlink() and (d / "daolab-tripwire.py").read_bytes() == checker_bytes()
    assert (precious / "daolab-tripwire.py").read_text() == "keep\n"


@needs_ansible
def test_a_failed_staging_says_only_fixed_text(lab):
    parent = lab.dir / "root" / "var" / "lib"
    parent.mkdir(parents=True)
    (parent / "daolab").write_text(PLANT)                         # a file where the dir goes
    rc, _ = stage(lab)
    assert rc != 0 and "tripwire stage: failed" in lab.stdout
    assert PLANT not in lab.stdout


@needs_ansible
@pytest.mark.parametrize("root", ["relative", "/a/../b", "/a b", "/a;id"])
def test_a_bad_prefix_is_refused(lab, root):
    rc, _ = stage(lab, daolab_dpu_root=root)
    assert rc != 0 and "tripwire stage: bad input" in lab.stdout


# ============================================================================================
# dputransport.run_root_text
# ============================================================================================
@pytest.fixture
def known_hosts(tmp_path):
    p = tmp_path / "known_hosts"
    p.write_text("10.68.0.190 ssh-ed25519 AAAAtest\n")
    return str(p)


@pytest.fixture
def recorded(monkeypatch):
    calls = []

    def fake(argv, stdin, timeout, env):
        calls.append({"argv": list(argv), "stdin": stdin, "timeout": timeout, "env": env})
        return 0, b"tripwire:ok\n"

    monkeypatch.setattr(dputransport, "_run_text", fake)
    return calls


def test_the_raw_ssh_argv_is_the_restores_plus_dash_b(known_hosts, recorded, monkeypatch):
    monkeypatch.setenv("DAOLAB_UNRELATED", "x")
    t = SshTransport("10.68.0.190", "dao-test", known_hosts)
    data = PLANT.encode()
    assert t.run_root_text(DPU_TRIPWIRE_SCRIPT, ARGS, stdin=data, timeout=9) == \
        (0, b"tripwire:ok\n")
    [call] = recorded
    assert call["argv"] == ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                            "-o", f"UserKnownHostsFile={known_hosts}", "-l", "dao-test",
                            "10.68.0.190", "sudo", "-n", "/usr/bin/python3", "-I", "-B",
                            DPU_TRIPWIRE_SCRIPT, "--mode", "check"]
    assert (call["stdin"], call["timeout"]) == (data, 9)
    assert set(call["env"]) <= {"PATH", "HOME", "LC_ALL", "SSH_AUTH_SOCK"}
    # the restore's own argv has not changed
    assert t.argv("/a/x.py", ["--n", "1"])[-5:] == ["/usr/bin/python3", "-I", "/a/x.py",
                                                    "--n", "1"]


@pytest.mark.parametrize("script,args", [
    (DPU_TRIPWIRE_SCRIPT, ["--mode", "check;id"]), (DPU_TRIPWIRE_SCRIPT, ["$(id)"]),
    (DPU_TRIPWIRE_SCRIPT, ["a b"]), (DPU_TRIPWIRE_SCRIPT, ["--test-nonroot"]),
    (DPU_TRIPWIRE_SCRIPT, "--mode"), ("relative.py", ARGS), ("/a/../b.py", ARGS),
    ("/a/b.sh", ARGS)])
def test_the_raw_method_refuses_what_run_root_refuses(known_hosts, recorded, tmp_path, script,
                                                      args):
    for t in (SshTransport("10.68.0.190", "dao-test", known_hosts),
              LocalTransport(prefix=str(tmp_path))):
        with pytest.raises(TransportError, match="dputransport:bad_args"):
            t.run_root_text(script, args, stdin=b"", timeout=5)
    assert recorded == []


def test_the_raw_method_needs_the_known_hosts_file(tmp_path, recorded):
    t = SshTransport("10.68.0.190", "dao-test", str(tmp_path / "nope"))
    with pytest.raises(TransportError, match="dputransport:known_hosts"):
        t.run_root_text(DPU_TRIPWIRE_SCRIPT, ARGS, stdin=b"", timeout=5)
    assert recorded == []


def local(tmp_path, body):
    """A LocalTransport whose staged script is `body`."""
    script = tmp_path / "dpu" / DPU_TRIPWIRE_SCRIPT.lstrip("/")
    script.parent.mkdir(parents=True)
    script.write_text(body)
    return LocalTransport(prefix=str(tmp_path / "dpu"))


def test_raw_output_and_rc_come_back_and_only_the_rc_is_logged(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    t = local(tmp_path, "import sys\nd = sys.stdin.buffer.read()\n"
                        "sys.stdout.buffer.write(b'not a report ' + d)\n"
                        "sys.stderr.write('err ' + d.decode())\nsys.exit(2)\n")
    assert t.run_root_text(DPU_TRIPWIRE_SCRIPT, ARGS, stdin=PLANT.encode(), timeout=30) == \
        (2, b"not a report " + PLANT.encode())
    assert t.calls[0]["args"] == ARGS and t.calls[0]["argv"][1:3] == ["-I", "-B"]
    assert PLANT not in json.dumps(t.calls[0]["argv"])
    assert "event=dpu_run_text rc=2" in caplog.text
    assert PLANT not in caplog.text


def test_large_input_and_output_do_not_block_each_other(tmp_path):
    """Both bigger than any pipe buffer: the output starts before the input is all read."""
    t = local(tmp_path, "import sys\nn = 0\nwhile True:\n"
                        "    d = sys.stdin.buffer.read(65536)\n    if not d: break\n"
                        "    sys.stdout.buffer.write(d)\n    sys.stdout.buffer.flush()\n")
    data = os.urandom(1024) * 4096                                 # 4 MiB
    rc, out = t.run_root_text(DPU_TRIPWIRE_SCRIPT, ARGS, stdin=data, timeout=60)
    assert rc == 0 and hashlib.sha256(out).digest() == hashlib.sha256(data).digest()


def test_output_over_the_limit_stops_the_process(tmp_path, monkeypatch, caplog):
    assert dputransport.MAX_TEXT == 16 * 1024 * 1024
    monkeypatch.setattr(dputransport, "MAX_TEXT", 100_000)
    t = local(tmp_path, f"import sys\nwhile True:\n    sys.stdout.write('{PLANT}' * 1000)\n")
    start = time.monotonic()
    with pytest.raises(TransportError, match="dputransport:too_large") as e:
        t.run_root_text(DPU_TRIPWIRE_SCRIPT, ARGS, stdin=b"", timeout=60)
    assert time.monotonic() - start < 30
    assert e.value.__cause__ is None and PLANT not in caplog.text


def test_output_of_exactly_the_limit_is_fine(tmp_path, monkeypatch):
    monkeypatch.setattr(dputransport, "MAX_TEXT", 100_000)
    t = local(tmp_path, "import sys\nsys.stdout.write('x' * 100000)\n")
    rc, out = t.run_root_text(DPU_TRIPWIRE_SCRIPT, ARGS, stdin=b"", timeout=60)
    assert rc == 0 and len(out) == 100_000


@pytest.mark.parametrize("body", [
    "import time\ntime.sleep(60)\n",                               # silent, stdout open
    "import os, time\nos.close(1)\ntime.sleep(60)\n"])             # stdout closed, still running
def test_the_raw_method_times_out(tmp_path, body):
    start = time.monotonic()
    with pytest.raises(TransportError, match="dputransport:timeout") as e:
        local(tmp_path, body).run_root_text(DPU_TRIPWIRE_SCRIPT, ARGS, stdin=b"x" * 2_000_000,
                                            timeout=1)
    assert time.monotonic() - start < 30
    assert e.value.__cause__ is None


def test_a_script_that_never_reads_its_input_still_answers(tmp_path):
    t = local(tmp_path, "print('tripwire:ok')\n")
    assert t.run_root_text(DPU_TRIPWIRE_SCRIPT, ARGS, stdin=b"x" * 2_000_000, timeout=30) == \
        (0, b"tripwire:ok\n")


def test_a_process_that_cannot_start_is_a_fixed_error(tmp_path):
    t = LocalTransport(prefix=str(tmp_path), python=str(tmp_path / PLANT))
    with pytest.raises(TransportError, match="dputransport:exec") as e:
        t.run_root_text(DPU_TRIPWIRE_SCRIPT, ARGS, stdin=b"", timeout=5)
    assert PLANT not in str(e.value) and e.value.__cause__ is None


def test_run_root_still_accepts_only_a_restore_report(tmp_path):
    t = local(tmp_path, "print('tripwire:ok')\n")
    with pytest.raises(TransportError, match="dputransport:bad_report"):
        t.run_root(DPU_TRIPWIRE_SCRIPT, ARGS, stdin=b"", timeout=30)


# ============================================================================================
# The real checker through the chosen delivery, on a fake board
# ============================================================================================
class FakeDpu:
    """The fake board plus the place the checker is staged: <top>/dpu/var/lib/daolab/tripwire."""

    def __init__(self, top):
        self.root, self.proc = dpu().make_tree(str(top / "board"))
        self.prefix = str(top / "dpu")
        self.transport = LocalTransport(prefix=self.prefix,
                                        extra_args=["--root", self.root, "--proc", self.proc])

    def run(self, mode, data):
        return self.transport.run_root_text(DPU_TRIPWIRE_SCRIPT, ["--mode", mode], stdin=data,
                                            timeout=60)

    def baseline(self, ignore=None, version=1):
        rc, out = self.run("collect", json.dumps(dpu().collect_doc(ignore)).encode())
        assert rc == 0
        return tripwire.build_baseline(out, "test", version, ignore)

    def plant(self):
        dpu().write(self.root, f"etc/sudoers.d/{PLANT}", f"{PLANT} ALL=(ALL) ALL\n", 0o440)
        dpu().write(self.root, f"tmp/{PLANT}-1", "x")
        dpu().write(self.root, f"tmp/{PLANT}-2", "x")


PLANTED = ["tripwire:sudo:1", "tripwire:tmp:2"]


@needs_ansible
def test_the_staged_checker_checks_and_collects_a_fake_board(lab, caplog):
    caplog.set_level(logging.DEBUG)
    d = FakeDpu(lab.dir)
    rc, _ = stage(lab, daolab_dpu_root=d.prefix)
    assert rc == 0, lab.stdout[-3000:]
    data = json.dumps(d.baseline()).encode()
    assert tripwire.check_items(*d.run("check", data)) == []
    d.plant()
    rc, out = d.run("check", data)
    assert tripwire.check_items(rc, out) == PLANTED
    assert PLANT.encode() not in out and PLANT not in caplog.text
    # the baseline went over stdin only: it is nowhere on the "DPU", nor in the argv
    for dirpath, _, files in os.walk(d.prefix):
        assert [f for f in files if f != "daolab-tripwire.py"] == []
    assert all(len(a) < 4096 for c in d.transport.calls for a in c["argv"])
    with pytest.raises(tripwire.TripwireError, match="bad_input"):
        tripwire.check_items(*d.run("check", b"{}"))
    with pytest.raises(tripwire.TripwireError, match="bad_input"):
        tripwire.collect_text(*d.run("collect", b"{}"))


def test_the_engine_with_the_real_checker_from_quarantine_to_rebaseline(db, tmp_path,
                                                                        monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    d = FakeDpu(tmp_path)
    staged = d.prefix + DPU_TRIPWIRE_SCRIPT
    os.makedirs(os.path.dirname(staged))
    shutil.copyfile(CHECKER, staged)
    tdir = tmp_path / "baselines"
    tdir.mkdir()
    doc = d.baseline({"tmp": ["tmp/pci-after.txt"]})
    (tdir / "synthetic-test.json").write_text(json.dumps(doc, indent=2) + "\n")
    monkeypatch.setattr(config, "settings",
                        dataclasses.replace(config.settings, tripwire_dir=str(tdir)))
    sid = mk_setup(db, "tb", ["wire"], dpu_hw_class="test")
    rid = mk_res(db, sid, mk_usecase(db, "uc", ["wire"], hw_class="test"), T(7), T(8),
                 state="cleaning")
    for name in ("adm-a", "adm-b"):
        mk_user(db, name, "admin")
    admins = [db.execute("SELECT * FROM users WHERE username = ?", (n,)).fetchone()
              for n in ("adm-a", "adm-b")]
    rn = MockRunner()
    rn.transport, rn.dpu_root = d.transport, d.prefix

    def job(kind):
        jid = models.create_job(db, rid, kind)
        engine.tick(db, NOW, rn, SchedConfig())
        return models.job_by_id(db, jid), models.reservation_by_id(db, rid)["state"]

    d.plant()
    row, state = job("cleanup")
    assert state == "quarantined"
    assert row["error"] == "residue after cleanup: " + ", ".join(PLANTED)
    aid = approvals.request(db, "tripwire_rebaseline", "test", admins[0])
    approvals.decide(db, aid, admins[1], True, models.utcnow())
    row, state = job("reconcile")
    assert (row["state"], state) == ("succeeded", "released")
    assert tripwire.read_baseline(str(tdir), "test").version == 2
    assert sorted(os.listdir(tdir)) == ["synthetic-test.json", "synthetic-test.v1.json"]
    assert PLANT not in "\n".join(db.iterdump()) + caplog.text


def test_python_dash_b_leaves_no_bytecode_next_to_the_checker(tmp_path):
    d = FakeDpu(tmp_path)
    staged = d.prefix + DPU_TRIPWIRE_SCRIPT
    os.makedirs(os.path.dirname(staged))
    shutil.copyfile(CHECKER, staged)
    d.baseline()
    assert os.listdir(os.path.dirname(staged)) == ["daolab-tripwire.py"]
    assert subprocess.run([sys.executable, "-I", "-B", staged], input=b"",
                          capture_output=True).returncode == 2
