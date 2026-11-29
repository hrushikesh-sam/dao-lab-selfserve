"""B-110: snapshot_stage.yml (stage the sealed snapshot for a restore), run by real
ansible-playbook on the fake lab; plus a repo scan that sudo I/O logging is never configured.

  snapshot_stage.yml  strict input checks (public_id ^[0-9a-f]{32}$, the controller source path,
                      the expected sha256) -> lab's uid -> the root-only restore dir (0700) with
                      the leftovers of a dead run removed -> copy <public_id>.age (0600) and
                      daolab-restore.py (0600) -> sha256 of the staged file == hdr.json's
                      age_sha256, else it is removed and the play fails -> {"staged": true,
                      "owner_uid": n} to daolab_output_file. Ciphertext only; S never comes here.
                      With daolab_restore_unstage: true it only removes the staged files.

Same harness as tests/test_playbooks.py (local connection, fakes on PATH, path prefixes, become
off). The DPU paths live under daolab_dpu_root; the controller side is a temp dir.
"""
import hashlib
import json
import os
import re
import stat

import pytest
import yaml

from tests.test_playbooks import ANSIBLE, REPO, Lab, clean_state

pytestmark = pytest.mark.skipif(not ANSIBLE, reason="ansible-playbook not installed "
                                                    "(pip install -e .[ansible])")

PID = "0123456789abcdef0123456789abcdef"
MISSING = object()


class Stage:
    def __init__(self, lab, uid=None):
        self.lab = lab
        self.root = lab.dir / "root"
        self.restdir = self.root / "var" / "lib" / "daolab" / "restore"
        self.ctrl = lab.dir / "ctrl" / "u1"
        self.ctrl.mkdir(parents=True)
        self.src = self.ctrl / f"{PID}.age"
        self.data = b"age-encryption.org/v1 stand-in " + os.urandom(64)
        self.src.write_bytes(self.data)
        os.chmod(self.src, 0o600)
        self.sha = hashlib.sha256(self.data).hexdigest()
        state = clean_state()
        state["users"] = {"lab": {"password": None, "locked": False, "expires": None,
                                  "uid": os.getuid() if uid is None else uid}}
        lab.set(state)

    @property
    def staged(self):
        return self.restdir / f"{PID}.age"

    @property
    def script(self):
        return self.restdir / "daolab-restore.py"

    def run(self, **over):
        ev = {"daolab_dpu_root": str(self.root), "ansible_become": False,
              "daolab_restore_public_id": PID, "daolab_restore_src": str(self.src),
              "daolab_restore_sha256": self.sha}
        ev.update(over)
        return self.lab.run("snapshot_stage.yml",
                            **{k: v for k, v in ev.items() if v is not MISSING})


@pytest.fixture
def lab(tmp_path):
    return Lab(tmp_path)


@pytest.fixture
def stage(lab):
    return Stage(lab)


def mode(p):
    return stat.S_IMODE(os.lstat(p).st_mode)


def test_stage_copies_the_ciphertext_and_the_script_root_only(lab, stage):
    assert os.path.isfile(os.path.join(REPO, "playbooks", "snapshot_stage.yml")), \
        "playbooks/snapshot_stage.yml is not written yet"
    assert stage.run() == 0, lab.stdout[-3000:]
    assert mode(stage.restdir) == 0o700
    assert stage.staged.read_bytes() == stage.data and mode(stage.staged) == 0o600
    with open(os.path.join(REPO, "playbooks", "files", "daolab-restore.py"), "rb") as fh:
        assert stage.script.read_bytes() == fh.read()
    assert mode(stage.script) == 0o600
    assert lab.output() == {"staged": True, "owner_uid": os.getuid()}
    assert "step: stage_snapshot" in lab.stdout
    assert sorted(os.listdir(stage.restdir)) == [f"{PID}.age", "daolab-restore.py"]


def test_a_sha256_mismatch_removes_the_staged_file_and_fails(lab, stage):
    assert stage.run(daolab_restore_sha256="0" * 64) != 0
    assert "snapshot stage: sha256 mismatch" in lab.stdout
    assert not stage.staged.exists()
    assert not lab.out_path.exists()


@pytest.mark.parametrize("over", [
    {"daolab_restore_public_id": PID.upper()},
    {"daolab_restore_public_id": PID[:31]},
    {"daolab_restore_public_id": "../" + PID[3:]},
    {"daolab_restore_public_id": "*"},
    {"daolab_restore_public_id": MISSING},
    {"daolab_restore_src": "relative/x.age"},
    {"daolab_restore_src": "/tmp/other.age"},
    {"daolab_restore_src": "/a/../" + PID + ".age"},
    {"daolab_restore_src": MISSING},
    {"daolab_restore_sha256": "AB" * 32},
    {"daolab_restore_sha256": "0" * 63},
    {"daolab_restore_sha256": MISSING},
], ids=lambda o: next(iter(o)) + "=" + ("missing" if next(iter(o.values())) is MISSING
                                        else str(next(iter(o.values())))[:12]))
def test_bad_inputs_are_refused_before_anything_reaches_the_dpu(lab, stage, over):
    assert stage.run(**over) != 0
    assert "snapshot stage: bad input" in lab.stdout
    assert not stage.restdir.exists()
    assert not lab.out_path.exists()
    assert not lab.calls("getent")


def test_leftovers_of_a_dead_run_are_removed_first(lab, stage):
    stage.restdir.mkdir(parents=True)
    os.chmod(stage.restdir, 0o700)
    (stage.restdir / ("f" * 32 + ".age")).write_bytes(b"old ciphertext")
    assert stage.run() == 0, lab.stdout[-3000:]
    assert sorted(os.listdir(stage.restdir)) == [f"{PID}.age", "daolab-restore.py"]
    assert "restore dir leftovers removed: 1" in lab.stdout


def test_unstage_removes_the_staged_files_only(lab, stage):
    assert stage.run() == 0, lab.stdout[-3000:]
    (stage.restdir / "unrelated").write_text("x")
    assert stage.run(daolab_restore_unstage=True, daolab_restore_src=MISSING,
                     daolab_restore_sha256=MISSING) == 0, lab.stdout[-3000:]
    assert sorted(os.listdir(stage.restdir)) == ["unrelated"]


def test_a_lab_login_without_a_uid_fails(lab):
    stage = Stage(lab)
    lab.set(clean_state())                         # no `lab` user on the fake DPU
    assert stage.run() != 0
    assert "snapshot stage: no uid for the lab login" in lab.stdout
    assert not stage.staged.exists()


def test_the_playbook_never_takes_s_or_a_secret():
    text = open(os.path.join(REPO, "playbooks", "snapshot_stage.yml")).read()
    vars_used = set(re.findall(r"\bdaolab_[a-z0-9_]+", text))
    assert vars_used <= {"daolab_restore_public_id", "daolab_restore_src",
                         "daolab_restore_sha256", "daolab_restore_unstage", "daolab_dpu_root",
                         "daolab_output_file", "daolab_access_login", "daolab_members",
                         "daolab_playbooks", "daolab_repo"}, vars_used
    assert "AGE-SECRET-KEY" not in text and "_secret" not in text


def test_every_failure_message_is_fixed():
    plays = yaml.safe_load(open(os.path.join(REPO, "playbooks", "snapshot_stage.yml")))
    msgs = []

    def walk(obj):
        if isinstance(obj, dict):
            if isinstance(obj.get("ansible.builtin.assert"), dict):
                msgs.append(obj["ansible.builtin.assert"].get("fail_msg"))
            if isinstance(obj.get("ansible.builtin.fail"), dict):
                msgs.append(obj["ansible.builtin.fail"].get("msg"))
            for v in obj.values():
                walk(v)
        elif isinstance(obj, list):
            for x in obj:
                walk(x)
    walk(plays)
    assert msgs
    for m in msgs:
        assert isinstance(m, str) and m.startswith("snapshot stage: ") and "{{" not in m, m


def test_the_copy_and_checksum_tasks_hide_their_output():
    """Safe diagnostics: a failing copy's message would carry paths, so those tasks are no_log."""
    plays = yaml.safe_load(open(os.path.join(REPO, "playbooks", "snapshot_stage.yml")))
    found = []

    def walk(obj):
        if isinstance(obj, dict):
            if any(k in obj for k in ("ansible.builtin.copy", "ansible.builtin.stat")) \
                    and "delegate_to" not in obj:
                found.append(obj)
            for v in obj.values():
                walk(v)
        elif isinstance(obj, list):
            for x in obj:
                walk(x)
    walk(plays)
    assert found
    for t in found:
        assert t.get("no_log") is True, t.get("name")


# ---- sudo I/O logging would record S (Akshay's review, 30 Nov) ------------------------------------

def test_no_playbook_or_inventory_file_configures_sudo_io_logging():
    """S travels on the stdin of `sudo -n /usr/bin/python3 -I daolab-restore.py`. sudo's
    log_input / log_output (I/O logging, iolog_dir) would write that stdin to disk on the DPU.
    The lab drop-in's exact text is pinned by tests/test_playbooks.py::test_deploy_access_with_a_key;
    this catches any other file in the repo that would turn it on."""
    hits = []
    for top in ("playbooks", "inventory"):
        for dirpath, _dirs, files in os.walk(os.path.join(REPO, top)):
            for name in files:
                path = os.path.join(dirpath, name)
                try:
                    text = open(path, encoding="utf-8", errors="replace").read()
                except OSError:
                    continue
                if re.search(r"log_input|log_output|iolog", text, re.IGNORECASE):
                    hits.append(os.path.relpath(path, REPO))
    assert hits == []
