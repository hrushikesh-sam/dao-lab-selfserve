"""B-110: service/dputransport.py, how the engine runs one root script on a setup's DPU with S
on stdin (errata E-5; task list Q-SSH; FINDINGS §5 and Q-4).

  SshTransport    resolves the DPU from the inventory with yaml.safe_load (no templating),
                  then runs exactly
                  ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile=<f>
                      -l <user> <host> sudo -n /usr/bin/python3 -I <script> <args...>
                  with S as the process's stdin, captured output and a timeout. No shell on the
                  controller; ssh joins the remote command into one string for the DPU's login
                  shell, so every argument must pass a strict allowlist first (Q-4).
  LocalTransport  runs the same script and arguments locally with the same stdin (tests).

No test here runs ssh: the SSH transport is tested by recording the argv it WOULD run.
"""
import json
import logging
import os
import subprocess
import sys

import pytest
import yaml

from service import dputransport
from service.dputransport import LocalTransport, SshTransport, TransportError

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
S = ("AGE-SECRET-KEY-1" + "Q" * 58).encode()       # the S-shaped canary, built at run time
SCRIPT = "/var/lib/daolab/restore/daolab-restore.py"
ARGS = ["--home", "/home/lab", "--skel", "/etc/skel", "--owner-uid", "1001",
        "--ciphertext", "/var/lib/daolab/restore/0123456789abcdef0123456789abcdef.age",
        "--compression", "gzip", "--cap-bytes", "536870912", "--age", "/usr/local/bin/age"]
REPORT = {"status": "restored", "reason": "ok", "files": 3}
PLANT = "PLANTED-b110-tr2"


class Recorder:
    """Stands in for subprocess.run: records argv, stdin, env and timeout; answers `out`."""

    def __init__(self, stdout=None, rc=0, stderr=b"", raise_=None):
        self.calls = []
        self.stdout = (json.dumps(REPORT) + "\n").encode() if stdout is None else stdout
        self.rc, self.stderr, self.raise_ = rc, stderr, raise_

    def __call__(self, argv, **kw):
        self.calls.append({"argv": list(argv), **kw})
        if self.raise_ is not None:
            raise self.raise_
        return subprocess.CompletedProcess(argv, self.rc, self.stdout, self.stderr)


@pytest.fixture
def known_hosts(tmp_path):
    p = tmp_path / "known_hosts"
    p.write_text("10.68.0.190 ssh-ed25519 AAAAtest\n")
    return str(p)


def ssh(known_hosts, rec, host="10.68.0.190", user="dao-test"):
    return SshTransport(host, user, known_hosts, run=rec)


# ---- the argv ---------------------------------------------------------------------------------

def test_the_ssh_argv_is_exactly_the_contract(known_hosts):
    rec = Recorder()
    rc, report = ssh(known_hosts, rec).run_root(SCRIPT, ARGS, stdin=S, timeout=900)
    assert (rc, report) == (0, REPORT)
    [call] = rec.calls
    assert call["argv"] == ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                            "-o", f"UserKnownHostsFile={known_hosts}", "-l", "dao-test",
                            "10.68.0.190", "sudo", "-n", "/usr/bin/python3", "-I", SCRIPT] + ARGS
    assert call["input"] == S
    assert call["capture_output"] is True and call["timeout"] == 900
    assert "shell" not in call or call["shell"] is False


def test_s_is_only_on_stdin_never_in_argv_or_env(known_hosts, monkeypatch):
    monkeypatch.setenv("DAOLAB_UNRELATED", "x")
    rec = Recorder()
    ssh(known_hosts, rec).run_root(SCRIPT, ARGS, stdin=S, timeout=60)
    [call] = rec.calls
    assert not any(S.decode() in a for a in call["argv"])
    env = call["env"]
    assert set(env) <= {"PATH", "HOME", "LC_ALL", "SSH_AUTH_SOCK"}
    assert S.decode() not in json.dumps(env)
    assert "DAOLAB_UNRELATED" not in env


def test_logs_carry_rc_and_status_only_never_stdin_or_stderr(known_hosts, caplog):
    caplog.set_level(logging.DEBUG)
    rec = Recorder(stderr=f"Warning: {PLANT} {S.decode()}".encode())
    ssh(known_hosts, rec).run_root(SCRIPT, ARGS, stdin=S, timeout=60)
    assert "status=restored" in caplog.text and "rc=0" in caplog.text
    assert PLANT not in caplog.text and S.decode() not in caplog.text


@pytest.mark.parametrize("bad", ["; rm -rf /", "$(id)", "`id`", "a b", "x'y", 'x"y', "a|b",
                                 "a&b", "a>b", "~root", "*", "a\nb", "", "--test-nonroot"])
def test_a_hostile_argument_is_refused_before_ssh_runs(known_hosts, bad):
    rec = Recorder()
    with pytest.raises(TransportError) as e:
        ssh(known_hosts, rec).run_root(SCRIPT, ARGS[:-1] + [bad], stdin=S, timeout=60)
    assert str(e.value) == "dputransport:bad_args"
    assert rec.calls == []


@pytest.mark.parametrize("script", ["relative.py", "/var/lib/daolab/x.sh", "/a b/x.py",
                                    "/var/lib/../etc/x.py"])
def test_a_bad_script_path_is_refused(known_hosts, script):
    rec = Recorder()
    with pytest.raises(TransportError, match="dputransport:bad_args"):
        ssh(known_hosts, rec).run_root(script, ARGS, stdin=S, timeout=60)
    assert rec.calls == []


@pytest.mark.parametrize("host,user", [("10.68.0.190; id", "dao-test"), ("-oProxyCommand=x", "u"),
                                       ("10.68.0.190", "root;id"), ("10.68.0.190", "-l")])
def test_a_bad_host_or_user_is_refused(known_hosts, host, user):
    with pytest.raises(TransportError, match="dputransport:inventory"):
        SshTransport(host, user, known_hosts, run=Recorder())


def test_a_missing_known_hosts_file_is_refused(tmp_path):
    rec = Recorder()
    t = SshTransport("10.68.0.190", "dao-test", str(tmp_path / "nope"), run=rec)
    with pytest.raises(TransportError, match="dputransport:known_hosts"):
        t.run_root(SCRIPT, ARGS, stdin=S, timeout=60)
    assert rec.calls == []


def test_a_relative_known_hosts_path_is_refused():
    with pytest.raises(TransportError, match="dputransport:known_hosts"):
        SshTransport("10.68.0.190", "dao-test", "known_hosts", run=Recorder())


# ---- timeout and the report ---------------------------------------------------------------------

def test_a_timeout_is_a_fixed_error(known_hosts):
    rec = Recorder(raise_=subprocess.TimeoutExpired(["ssh"], 5, output=S, stderr=S))
    with pytest.raises(TransportError) as e:
        ssh(known_hosts, rec).run_root(SCRIPT, ARGS, stdin=S, timeout=5)
    assert str(e.value) == "dputransport:timeout"
    assert e.value.__cause__ is None and e.value.__suppress_context__


def test_ssh_that_cannot_start_is_a_fixed_error(known_hosts):
    rec = Recorder(raise_=FileNotFoundError(2, "No such file", "ssh"))
    with pytest.raises(TransportError, match="dputransport:exec"):
        ssh(known_hosts, rec).run_root(SCRIPT, ARGS, stdin=S, timeout=5)


@pytest.mark.parametrize("stdout", [
    b"", b"not json\n", b'{"status": "restored"}\n',
    b'{"status": "restored", "reason": "ok", "files": 1, "extra": 1}\n',
    b'{"status": "weird", "reason": "ok", "files": 1}\n',
    b'{"status": "restored", "reason": "Bad Reason!", "files": 1}\n',
    b'{"status": "restored", "reason": "ok", "files": -1}\n',
    b'{"status": "restored", "reason": "ok", "files": true}\n',
    b'{"status": "restored", "reason": "ok", "files": 1}\n{"status": "refused", "reason": "x", "files": 0}\n',
    b'["restored"]\n',
])
def test_anything_but_one_report_line_is_bad_report(known_hosts, stdout):
    with pytest.raises(TransportError) as e:
        ssh(known_hosts, Recorder(stdout=stdout)).run_root(SCRIPT, ARGS, stdin=S, timeout=5)
    assert str(e.value) == "dputransport:bad_report"


def test_a_refused_report_comes_back_with_its_rc(known_hosts):
    out = b'{"status": "refused", "reason": "home_not_empty", "files": 0}\n'
    rc, report = ssh(known_hosts, Recorder(stdout=out, rc=1)).run_root(SCRIPT, ARGS, stdin=S,
                                                                       timeout=5)
    assert (rc, report["status"], report["reason"]) == (1, "refused", "home_not_empty")


# ---- the inventory (yaml.safe_load) -------------------------------------------------------------

def write_inv(tmp_path, doc, host_vars=None, group_vars=None):
    inv = tmp_path / "inv"
    inv.mkdir(exist_ok=True)
    (inv / "hosts.yml").write_text(yaml.safe_dump(doc))
    for d, files in (("host_vars", host_vars or {}), ("group_vars", group_vars or {})):
        if files:
            (inv / d).mkdir(exist_ok=True)
            for name, data in files.items():
                (inv / d / f"{name}.yml").write_text(yaml.safe_dump(data))
    return str(inv / "hosts.yml")


def inv_doc(**dpu_vars):
    return {"all": {"children": {
        "xcp_hosts": {"vars": {"ansible_connection": "local"},
                      "hosts": {"tg-01-xcp": {"ansible_host": "10.68.0.52"}}},
        "dpus": {"hosts": {"dpu-01": {"ansible_host": "10.68.0.190", "ansible_user": "dao-test",
                                      "ansible_become": True, **dpu_vars}}}}}}


def test_the_repo_inventory_resolves_dpu_01():
    host, user = dputransport.resolve_dpu(os.path.join(REPO, "inventory", "hosts.yml"), "dpu-01")
    assert (host, user) == ("10.68.0.190", "dao-test")


def test_from_inventory_builds_the_transport(tmp_path, known_hosts):
    rec = Recorder()
    t = SshTransport.from_inventory(write_inv(tmp_path, inv_doc()), "dpu-01", known_hosts, run=rec)
    t.run_root(SCRIPT, ARGS, stdin=S, timeout=5)
    assert rec.calls[0]["argv"][7:10] == ["-l", "dao-test", "10.68.0.190"]


def test_group_vars_in_the_inventory_and_a_host_vars_file_are_read(tmp_path):
    doc = inv_doc()
    del doc["all"]["children"]["dpus"]["hosts"]["dpu-01"]["ansible_user"]
    doc["all"]["children"]["dpus"]["vars"] = {"ansible_user": "ops"}
    path = write_inv(tmp_path, doc, host_vars={"dpu-01": {"ansible_host": "10.0.0.9"}})
    assert dputransport.resolve_dpu(path, "dpu-01") == ("10.0.0.9", "ops")


@pytest.mark.parametrize("extra", [
    {"ansible_port": 2222}, {"ansible_ssh_common_args": "-o ProxyCommand=x"},
    {"ansible_ssh_private_key_file": "/k"}, {"ansible_connection": "local"},
    {"ansible_host_key_checking": False}, {"ansible_host": "{{ lookup('pipe','id') }}"},
    {"ansible_user": "{{ x }}"}, {"ansible_host": "10.68.0.190 -oX"},
])
def test_anything_that_would_make_ssh_differ_from_ansible_is_refused(tmp_path, extra):
    with pytest.raises(TransportError, match="dputransport:inventory"):
        dputransport.resolve_dpu(write_inv(tmp_path, inv_doc(**extra)), "dpu-01")


@pytest.mark.parametrize("where", ["host_vars", "group_vars_all", "group_vars_dpus"])
def test_a_port_override_in_a_vars_file_is_refused(tmp_path, where):
    hv = {"dpu-01": {"ansible_port": 2222}} if where == "host_vars" else None
    gv = None
    if where == "group_vars_all":
        gv = {"all": {"ansible_port": 2222}}
    elif where == "group_vars_dpus":
        gv = {"dpus": {"ansible_ssh_extra_args": "-v"}}
    with pytest.raises(TransportError, match="dputransport:inventory"):
        dputransport.resolve_dpu(write_inv(tmp_path, inv_doc(), hv, gv), "dpu-01")


def test_an_unknown_host_or_a_missing_user_is_refused(tmp_path):
    with pytest.raises(TransportError, match="dputransport:inventory"):
        dputransport.resolve_dpu(write_inv(tmp_path, inv_doc()), "dpu-99")
    doc = inv_doc()
    del doc["all"]["children"]["dpus"]["hosts"]["dpu-01"]["ansible_user"]
    with pytest.raises(TransportError, match="dputransport:inventory"):
        dputransport.resolve_dpu(write_inv(tmp_path, doc), "dpu-01")


def test_a_host_listed_twice_with_different_addresses_is_refused(tmp_path):
    doc = inv_doc()
    doc["all"]["children"]["more"] = {"hosts": {"dpu-01": {"ansible_host": "10.9.9.9"}}}
    with pytest.raises(TransportError, match="dputransport:inventory"):
        dputransport.resolve_dpu(write_inv(tmp_path, doc), "dpu-01")


def test_yaml_tags_are_not_executed(tmp_path):
    inv = tmp_path / "hosts.yml"
    inv.write_text("all: !!python/object/apply:os.system ['true']\n")
    with pytest.raises(TransportError, match="dputransport:inventory"):
        dputransport.resolve_dpu(str(inv), "dpu-01")


# ---- LocalTransport -----------------------------------------------------------------------------

ECHO = """import hashlib, json, sys
data = sys.stdin.buffer.read()
json.dump({"status": "restored", "reason": "ok", "files": len(sys.argv) - 1}, sys.stdout)
sys.stdout.write("\\n")
open(sys.argv[sys.argv.index("--note") + 1], "w").write(
    json.dumps({"argv": sys.argv[1:], "sha": hashlib.sha256(data).hexdigest()}))
"""


def test_local_transport_runs_the_script_with_the_same_stdin(tmp_path):
    import hashlib
    root = tmp_path / "dpu"
    script = root / "var" / "lib" / "daolab" / "restore" / "daolab-restore.py"
    script.parent.mkdir(parents=True)
    script.write_text(ECHO)
    note = tmp_path / "note.json"
    t = LocalTransport(prefix=str(root), extra_args=["--note", str(note)])
    rc, report = t.run_root(SCRIPT, ["--home", "/home/lab"], stdin=S, timeout=30)
    assert rc == 0 and report["status"] == "restored"
    seen = json.loads(note.read_text())
    assert seen["sha"] == hashlib.sha256(S).hexdigest()
    assert seen["argv"][:2] == ["--home", str(root) + "/home/lab"]
    assert t.calls[0]["args"] == ["--home", "/home/lab"]          # what the engine passed
    assert not any(S.decode() in a for a in t.calls[0]["argv"])


def test_local_transport_applies_the_same_allowlist(tmp_path):
    t = LocalTransport(prefix=str(tmp_path))
    with pytest.raises(TransportError, match="dputransport:bad_args"):
        t.run_root(SCRIPT, ["--home", "$(id)"], stdin=S, timeout=5)
    with pytest.raises(TransportError, match="dputransport:bad_args"):
        t.run_root(SCRIPT, ["--test-nonroot"], stdin=S, timeout=5)


def test_local_transport_timeout(tmp_path):
    root = tmp_path / "dpu"
    script = root / "var" / "lib" / "daolab" / "restore" / "daolab-restore.py"
    script.parent.mkdir(parents=True)
    script.write_text("import time\ntime.sleep(30)\n")
    with pytest.raises(TransportError, match="dputransport:timeout"):
        LocalTransport(prefix=str(root)).run_root(SCRIPT, [], stdin=S, timeout=1)


def test_the_module_never_imports_a_shell_helper():
    src = open(os.path.join(REPO, "service", "dputransport.py")).read()
    assert "shell=True" not in src and "os.system" not in src and "os.popen" not in src
