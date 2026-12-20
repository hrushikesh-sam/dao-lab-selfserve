"""AUD-06: the reservation's generated access password must not be persisted by ansible-runner.

ansible-runner writes `extravars` to <private_data_dir>/env/extravars and keeps the folder after
the run, so a password booking used to leave its password in plain text under the job dir. As
F-5-1 does for the internal secret, the runner now writes the password to a 0600 file in the
runtime dir for the run only and passes just its PATH (`daolab_access_password_file`);
playbooks/group_vars/all.yml defines `daolab_access_password` as a lookup of that file ("" without
one). An explicit `-e daolab_access_password=...` (the playbook tests, a manual run) still wins.
"""
import dataclasses
import json
import os
import shutil
import stat
import types

import pytest

from service import config, runner
from service.runner import AnsibleRunner
from tests.conftest import REPO

PW = "AUD06canaryPw0rd"                       # 16 alphanumerics, like api._deploy_access makes
KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIDeploy+Key/0 alice@work"
BASE = {"id": 1, "job_id": 5, "job_created_at": "2026-09-01T09:00:00Z", "usecase": "u",
        "setup": "s", "user": "alice", "hw_class": "", "diy": False}
PW_RES = {**BASE, "ssh_pubkey": "", "access_password": PW}
KEY_RES = {**BASE, "ssh_pubkey": KEY, "access_password": None}


def steps(name, state="ok", detail=None):
    pass


def settings(tmp_path, **over):
    base = dict(artifacts_dir=str(tmp_path / "jobs"), playbooks_dir=os.path.join(REPO, "playbooks"),
                inventory=os.path.join(REPO, "inventory", "hosts.yml"), api_url="http://127.0.0.1:1",
                internal_secret="", otel_endpoint="", job_timeout_sec=120)
    return dataclasses.replace(config.settings, **{**base, **over})


@pytest.fixture
def rt(tmp_path, monkeypatch):
    d = tmp_path / "rt"
    d.mkdir(mode=0o700)
    monkeypatch.setenv("DAOLAB_RUNTIME_DIR", str(d))
    return d


def access_files(d):
    return [n for n in os.listdir(d) if n.startswith(runner.ACCESS_PASSWORD_FILE_PREFIX)]


def leaves(value):
    """Every scalar inside `value` (dict keys and values, list items), as strings."""
    if isinstance(value, dict):
        for k, v in value.items():
            yield str(k)
            yield from leaves(v)
    elif isinstance(value, (list, tuple, set)):
        for v in value:
            yield from leaves(v)
    else:
        yield str(value)


def test_extravars_carry_no_password_value(tmp_path):
    ev = AnsibleRunner(settings(tmp_path)).extravars(PW_RES)
    assert "daolab_access_password" not in ev
    assert [v for v in leaves(ev) if PW in v] == []


def test_the_password_is_a_0600_file_for_the_run_only(tmp_path, rt):
    seen = {}

    def fake_run(**kw):
        ev = kw["extravars"]
        path = ev["daolab_access_password_file"]
        seen.update(path=path, mode=stat.S_IMODE(os.stat(path).st_mode), text=open(path).read(),
                    has_value_var="daolab_access_password" in ev,
                    hits=[v for v in leaves([ev, kw["envvars"], kw.get("cmdline")]) if PW in v])
        return types.SimpleNamespace(status="successful", rc=0)

    assert AnsibleRunner(settings(tmp_path), run=fake_run).deploy(PW_RES, steps).ok
    assert seen["mode"] == 0o600 and seen["text"] == PW
    assert os.path.dirname(seen["path"]) == str(rt)
    assert not seen["has_value_var"] and seen["hits"] == []
    assert not os.path.exists(seen["path"]) and access_files(rt) == []


def test_the_password_file_is_removed_when_the_run_raises(tmp_path, rt):
    seen = {}

    def boom(**kw):
        seen["path"] = kw["extravars"]["daolab_access_password_file"]
        assert os.path.exists(seen["path"])
        raise RuntimeError("ansible-runner blew up")

    with pytest.raises(RuntimeError):
        AnsibleRunner(settings(tmp_path), run=boom).deploy(PW_RES, steps)
    assert not os.path.exists(seen["path"]) and access_files(rt) == []


@pytest.mark.parametrize("res", [KEY_RES, {**KEY_RES, "access_password": ""}, BASE],
                         ids=["none", "empty", "absent"])
def test_a_key_booking_writes_no_file_and_passes_no_file_var(tmp_path, rt, res):
    seen = {}

    def fake_run(**kw):
        seen["ev"] = dict(kw["extravars"])
        seen["files"] = access_files(rt)
        return types.SimpleNamespace(status="successful", rc=0)

    assert AnsibleRunner(settings(tmp_path), run=fake_run).deploy(res, steps).ok
    assert "daolab_access_password_file" not in seen["ev"]
    assert "daolab_access_password" not in seen["ev"]
    assert seen["files"] == [] and access_files(rt) == []


def test_a_stale_password_file_from_a_killed_run_is_swept_a_fresh_one_is_not(tmp_path, rt):
    p = runner.ACCESS_PASSWORD_FILE_PREFIX
    old, fresh = rt / (p + "old.txt"), rt / (p + "new.txt")
    for f in (old, fresh):
        f.write_text("x")
    os.utime(old, (1, 1))
    AnsibleRunner(settings(tmp_path))
    assert not old.exists() and fresh.exists()


# ---- canary: a fake ansible-runner that persists like the real one ---------------------------

def persisting_run(**kw):
    """What ansible-runner keeps in private_data_dir: env/extravars, env/envvars, and per run
    artifacts/<ident>/ with the command line, stdout and job events."""
    pdd = kw["private_data_dir"]
    os.makedirs(os.path.join(pdd, "env"), exist_ok=True)
    with open(os.path.join(pdd, "env", "extravars"), "w") as fh:
        json.dump(kw["extravars"], fh)
    with open(os.path.join(pdd, "env", "envvars"), "w") as fh:
        json.dump(kw["envvars"], fh)
    art = os.path.join(pdd, "artifacts", kw["ident"])
    os.makedirs(os.path.join(art, "job_events"), exist_ok=True)
    with open(os.path.join(art, "command"), "w") as fh:
        json.dump({"command": ["ansible-playbook", "-e", "@env/extravars", kw["playbook"]],
                   "cwd": kw["project_dir"], "env": kw["envvars"]}, fh)
    with open(os.path.join(art, "stdout"), "w") as fh:
        fh.write("PLAY RECAP\n")
    with open(os.path.join(art, "job_events", "1-start.json"), "w") as fh:
        json.dump({"event": "playbook_on_start", "event_data": {"playbook": kw["playbook"]}}, fh)
    return types.SimpleNamespace(status="successful", rc=0)


def grep_tree(root, needle):
    hits, files = [], 0
    for d, _, fs in os.walk(root):
        for f in fs:
            files += 1
            with open(os.path.join(d, f), "rb") as fh:
                if needle.encode() in fh.read():
                    hits.append(os.path.relpath(os.path.join(d, f), root))
    return hits, files


def test_access_password_is_not_in_extravars_or_artifacts(tmp_path, rt):
    s = settings(tmp_path)
    rn = AnsibleRunner(s, run=persisting_run)
    assert rn.deploy(PW_RES, steps).ok
    assert rn.cleanup(PW_RES, steps).ok
    job = rn.job_dir(PW_RES["job_id"])
    extravars = [os.path.join(d, f) for d, _, fs in os.walk(job) for f in fs if f == "extravars"]
    assert len(extravars) == 2, "the fake did not persist extravars"
    for path in extravars:
        ev = json.load(open(path))
        assert "daolab_access_password" not in ev
        assert os.path.basename(ev["daolab_access_password_file"]).startswith(
            runner.ACCESS_PASSWORD_FILE_PREFIX)
    hits, files = grep_tree(s.artifacts_dir, PW)
    assert files >= 10 and hits == [], f"the password was persisted in: {hits}"
    assert access_files(rt) == []


# ---- the real ansible-runner: the play still gets the password, nothing persisted has it ----

def _project(tmp_path):
    proj = tmp_path / "proj"
    (proj / "group_vars").mkdir(parents=True)
    (proj / "ansible.cfg").write_text("[defaults]\nretry_files_enabled = False\n")
    shutil.copy(os.path.join(REPO, "playbooks", "group_vars", "all.yml"), proj / "group_vars" / "all.yml")
    (proj / "inv.yml").write_text(
        "all:\n  hosts:\n    localhost:\n      ansible_connection: local\n"
        "      ansible_python_interpreter: '{{ ansible_playbook_python }}'\n")
    (proj / "deploy.yml").write_text(
        "- hosts: localhost\n  gather_facts: false\n  tasks:\n"
        # a use of the password like dpu_access's chpasswd: rendered, no_log
        "    - ansible.builtin.debug:\n        msg: \"{{ daolab_access_password }}\"\n      no_log: true\n"
        # proof of what reached the play (a digest, never the value)
        "    - ansible.builtin.copy:\n        dest: \"{{ daolab_output_file }}.seen\"\n"
        "        content: \"{{ daolab_access_password | hash('sha256') }}\"\n")
    return proj


def _real_run(tmp_path, res):
    pytest.importorskip("ansible_runner")
    if not runner.ansible_playbook_path():
        pytest.skip("ansible-playbook not installed")
    proj = _project(tmp_path)
    s = settings(tmp_path, playbooks_dir=str(proj), inventory=str(proj / "inv.yml"))
    result = AnsibleRunner(s).deploy(res, steps)
    assert result.ok, result.error
    seen = [os.path.join(d, f) for d, _, fs in os.walk(s.artifacts_dir) for f in fs if f.endswith(".seen")]
    assert len(seen) == 1
    return s, open(seen[0]).read()


def test_the_real_runner_gives_the_play_the_password_and_persists_none(tmp_path, rt):
    import hashlib
    s, digest = _real_run(tmp_path, PW_RES)
    assert digest == hashlib.sha256(PW.encode()).hexdigest(), "the password did not reach the play"
    hits, files = grep_tree(s.artifacts_dir, PW)
    assert files > 3 and hits == [], f"the password was persisted in: {hits}"
    assert access_files(rt) == []


def test_the_real_runner_gives_a_key_booking_an_empty_password(tmp_path, rt):
    import hashlib
    _, digest = _real_run(tmp_path, KEY_RES)
    assert digest == hashlib.sha256(b"").hexdigest()
