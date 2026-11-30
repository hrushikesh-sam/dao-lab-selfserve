"""B-110: run one root script on a setup's DPU with S on its stdin (errata E-5; task list Q-SSH).

Pipelining is off (playbooks/ansible.cfg), so an Ansible module argument lands in a file on the
DPU: S can never be one. The restore therefore runs its DPU script over plain ssh, with S as the
process's stdin and nothing else:

    ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile=<known_hosts>
        -l <ansible_user> <ansible_host> sudo -n /usr/bin/python3 -I <script> <args...>

No shell on the controller (an argv list). ssh itself joins the remote command into ONE string
that the DPU account's login shell parses, so every argument must pass ARG_RE first (fixed flags,
32-hex public ids, fixed absolute paths, digits, "gzip"); anything else is refused before ssh
starts (FINDINGS Q-4). The test-only flag of daolab-restore.py is refused here too.

The DPU comes from the inventory, read with yaml.safe_load (no templating, no subprocess): the
setup's `kind: dpu` member names an inventory host whose ansible_host and ansible_user are what
the playbooks use. Anything that would make this ssh differ from Ansible's (a port, ssh args, a
key file, another connection type, host key checking off) is refused rather than ignored.

Logs carry the rc and the report's fixed status only: never stdin, stdout or stderr. Every
error is a TransportError whose str() is one fixed code (ERRORS).

B-112b-2: `run_root_text` runs a root script the same way (the same argument, host and
known_hosts checks, env and sudo -n, plus python's -B) and returns its raw stdout, at most
MAX_TEXT bytes, for the tripwire checker, whose output is not a restore report. The caller
parses it. stderr is dropped, and only the rc is logged. `run_root` is unchanged.
"""
import json
import logging
import os
import re
import selectors
import subprocess
import sys
import time
from typing import Callable, Protocol

import yaml

log = logging.getLogger("daolab.dputransport")

PYTHON = "/usr/bin/python3"
ERRORS = ("dputransport:bad_args", "dputransport:inventory", "dputransport:known_hosts",
          "dputransport:timeout", "dputransport:exec", "dputransport:bad_report",
          "dputransport:too_large")
MAX_TEXT = 16 * 1024 * 1024           # run_root_text: the most stdout it takes
TEST_ONLY_FLAGS = ("--test-nonroot",)
ARG_RE = re.compile(r"[A-Za-z0-9._/=:-]{1,4096}")
PATH_RE = re.compile(r"/[A-Za-z0-9._/-]{1,4095}")
HOST_RE = re.compile(r"(?=.{1,253}\Z)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
                     r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*")
USER_RE = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
REPORT_KEYS = ["status", "reason", "files"]
STATUSES = ("restored", "refused", "partial")
REASON_RE = re.compile(r"[a-z_]{1,32}")
# what would make this ssh reach the DPU differently from the playbooks: refused, never ignored
_REFUSED_VARS = ("ansible_port", "ansible_host_key_checking", "ansible_ssh_host",
                 "ansible_ssh_port", "ansible_ssh_user")


class TransportError(Exception):
    """str() is exactly one code from ERRORS; the message never holds data."""

    def __init__(self, code: str):
        assert code in ERRORS, code
        super().__init__(code)
        self.code = code


class DpuTransport(Protocol):
    def run_root(self, script_path: str, args: list[str], stdin: bytes,
                 timeout: float) -> tuple[int, dict]: ...

    def run_root_text(self, script_path: str, args: list[str], stdin: bytes,
                      timeout: float) -> tuple[int, bytes]: ...


# ---- arguments and the report -------------------------------------------------------------------

def _clean_path(path) -> bool:
    return (isinstance(path, str) and PATH_RE.fullmatch(path) is not None
            and os.path.normpath(path) == path
            and not any(p in (".", "..") for p in path.split("/")))


def check_args(script_path, args) -> None:
    """The remote command's words: a clean absolute .py path, then allowlisted arguments."""
    if not _clean_path(script_path) or not script_path.endswith(".py"):
        raise TransportError("dputransport:bad_args")
    if not isinstance(args, (list, tuple)):
        raise TransportError("dputransport:bad_args")
    for a in args:
        if not isinstance(a, str) or ARG_RE.fullmatch(a) is None or a in TEST_ONLY_FLAGS:
            raise TransportError("dputransport:bad_args")


def parse_report(stdout: bytes) -> dict:
    """Exactly one non-empty line holding {"status", "reason", "files"} with fixed values."""
    try:
        lines = [l for l in (stdout or b"").decode("ascii").splitlines() if l.strip()]
    except UnicodeDecodeError:
        raise TransportError("dputransport:bad_report") from None
    if len(lines) != 1:
        raise TransportError("dputransport:bad_report")
    try:
        doc = json.loads(lines[0])
    except ValueError:
        raise TransportError("dputransport:bad_report") from None
    if not isinstance(doc, dict) or list(doc) != REPORT_KEYS:
        raise TransportError("dputransport:bad_report")
    files = doc["files"]
    if (doc["status"] not in STATUSES or not isinstance(doc["reason"], str)
            or REASON_RE.fullmatch(doc["reason"]) is None
            or not isinstance(files, int) or isinstance(files, bool) or not 0 <= files < 2 ** 63):
        raise TransportError("dputransport:bad_report")
    return doc


def _env() -> dict[str, str]:
    """ssh's environment: what it needs to find its keys and agent, nothing else."""
    env = {"PATH": os.environ.get("PATH") or "/usr/bin:/bin", "LC_ALL": "C"}
    for name in ("HOME", "SSH_AUTH_SOCK"):
        if os.environ.get(name):
            env[name] = os.environ[name]
    return env


def _run(run: Callable, argv: list[str], stdin: bytes, timeout: float, env) -> tuple[int, dict]:
    try:
        p = run(argv, input=stdin, capture_output=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        log.warning("event=dpu_run rc=none status=timeout")
        raise TransportError("dputransport:timeout") from None
    except OSError:
        log.warning("event=dpu_run rc=none status=exec_failed")
        raise TransportError("dputransport:exec") from None
    try:
        report = parse_report(p.stdout)
    except TransportError:
        log.warning("event=dpu_run rc=%s status=bad_report", p.returncode)
        raise
    log.info("event=dpu_run rc=%s status=%s reason=%s files=%s", p.returncode,
             report["status"], report["reason"], report["files"])
    return p.returncode, report


def _pump(p, stdin: bytes, deadline: float) -> bytes:
    """Write stdin and read stdout at the same time (either can be larger than a pipe holds),
    until stdout ends. Raises TransportError past MAX_TEXT bytes or the deadline."""
    out, sent = bytearray(), 0
    view = memoryview(stdin)
    with selectors.DefaultSelector() as sel:
        for pipe, event in ((p.stdin, selectors.EVENT_WRITE), (p.stdout, selectors.EVENT_READ)):
            os.set_blocking(pipe.fileno(), False)
            sel.register(pipe, event)
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TransportError("dputransport:timeout")
            for key, _ in sel.select(left):
                if key.fileobj is p.stdout:
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        return bytes(out)
                    out += chunk
                    if len(out) > MAX_TEXT:
                        raise TransportError("dputransport:too_large")
                    continue
                try:
                    sent += os.write(key.fd, view[sent:sent + 65536])
                except BlockingIOError:
                    continue
                except BrokenPipeError:             # it stopped reading; its answer still counts
                    sent = len(view)
                if sent >= len(view):
                    sel.unregister(p.stdin)
                    p.stdin.close()


def _run_text(argv: list[str], stdin: bytes, timeout: float, env) -> tuple[int, bytes]:
    deadline = time.monotonic() + timeout
    try:
        p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, env=env, bufsize=0)
    except OSError:
        log.warning("event=dpu_run_text rc=none status=exec_failed")
        raise TransportError("dputransport:exec") from None
    try:
        out = _pump(p, stdin, deadline)
        rc = p.wait(timeout=max(0.0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        log.warning("event=dpu_run_text rc=none status=timeout")
        raise TransportError("dputransport:timeout") from None
    except TransportError as e:
        log.warning("event=dpu_run_text rc=none status=%s", e.code.partition(":")[2])
        raise
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()
        for pipe in (p.stdin, p.stdout):
            pipe.close()
    log.info("event=dpu_run_text rc=%s", rc)
    return rc, out


# ---- the inventory --------------------------------------------------------------------------------

def _load_yaml(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return yaml.safe_load(fh)
    except FileNotFoundError:
        return None
    except (OSError, yaml.YAMLError, UnicodeDecodeError):
        raise TransportError("dputransport:inventory") from None


def _walk(node, name, chain, found):
    """Collect (group chain, host vars) for every place `name` appears under a group node."""
    if not isinstance(node, dict):
        if node is None:
            return
        raise TransportError("dputransport:inventory")
    hosts = node.get("hosts") or {}
    children = node.get("children") or {}
    gvars = node.get("vars") or {}
    if not all(isinstance(x, dict) for x in (hosts, children, gvars)):
        raise TransportError("dputransport:inventory")
    if name in hosts:
        hv = hosts[name] or {}
        if not isinstance(hv, dict):
            raise TransportError("dputransport:inventory")
        found.append((chain, hv))
    for gname, child in children.items():
        _walk(child, name, chain + [(gname, child.get("vars") if isinstance(child, dict) else None)],
              found)


def _refuse_overrides(variables: dict) -> None:
    for key, value in variables.items():
        if not isinstance(key, str):
            raise TransportError("dputransport:inventory")
        if key in _REFUSED_VARS or key.startswith("ansible_ssh_"):
            raise TransportError("dputransport:inventory")
        if key == "ansible_connection" and value not in (None, "ssh"):
            raise TransportError("dputransport:inventory")


def resolve_dpu(inventory_path: str, name: str) -> tuple[str, str]:
    """(ansible_host, ansible_user) of inventory host `name`, merged the way Ansible does for
    what matters here: group vars (all, then each child group), the group_vars/<group>.yml
    files, the host's inventory vars, then host_vars/<name>.yml. Fails closed."""
    doc = _load_yaml(inventory_path)
    if not isinstance(doc, dict) or not isinstance(doc.get("all"), dict):
        raise TransportError("dputransport:inventory")
    if not isinstance(name, str) or HOST_RE.fullmatch(name) is None:
        raise TransportError("dputransport:inventory")
    top = doc["all"]
    found: list = []
    _walk(top, name, [("all", top.get("vars"))], found)
    if not found:
        raise TransportError("dputransport:inventory")
    base = os.path.dirname(os.path.abspath(inventory_path))
    results = set()
    for chain, hv in found:
        merged: dict = {}
        for gname, gvars in chain:
            for layer in (gvars or {}, _load_yaml(os.path.join(base, "group_vars", f"{gname}.yml"))
                          or {}):
                if not isinstance(layer, dict):
                    raise TransportError("dputransport:inventory")
                _refuse_overrides(layer)
                merged.update(layer)
        host_file = _load_yaml(os.path.join(base, "host_vars", f"{name}.yml")) or {}
        if not isinstance(host_file, dict):
            raise TransportError("dputransport:inventory")
        for layer in (hv, host_file):
            _refuse_overrides(layer)
            merged.update(layer)
        host, user = merged.get("ansible_host", name), merged.get("ansible_user")
        if not (isinstance(host, str) and HOST_RE.fullmatch(host)):
            raise TransportError("dputransport:inventory")
        if not (isinstance(user, str) and USER_RE.fullmatch(user)):
            raise TransportError("dputransport:inventory")
        results.add((host, user))
    if len(results) != 1:
        raise TransportError("dputransport:inventory")          # listed twice, differently
    return results.pop()


# ---- the transports -------------------------------------------------------------------------------

class SshTransport:
    """The real thing: ssh to the DPU's operator account, sudo -n to root, S on stdin."""

    def __init__(self, host: str, user: str, known_hosts: str, run: Callable | None = None):
        if not (isinstance(host, str) and HOST_RE.fullmatch(host)):
            raise TransportError("dputransport:inventory")
        if not (isinstance(user, str) and USER_RE.fullmatch(user)):
            raise TransportError("dputransport:inventory")
        known_hosts = os.path.expanduser(known_hosts or "")
        if not _clean_path(known_hosts):
            raise TransportError("dputransport:known_hosts")
        self.host, self.user, self.known_hosts = host, user, known_hosts
        self._run = run or subprocess.run

    @classmethod
    def from_inventory(cls, inventory_path: str, dpu_name: str, known_hosts: str,
                       run: Callable | None = None) -> "SshTransport":
        host, user = resolve_dpu(inventory_path, dpu_name)
        return cls(host, user, known_hosts, run=run)

    def argv(self, script_path: str, args: list[str]) -> list[str]:
        check_args(script_path, args)
        return ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o",
                f"UserKnownHostsFile={self.known_hosts}", "-l", self.user, self.host,
                "sudo", "-n", PYTHON, "-I", script_path] + list(args)

    def run_root(self, script_path: str, args: list[str], stdin: bytes,
                 timeout: float) -> tuple[int, dict]:
        argv = self.argv(script_path, args)
        if not os.path.isfile(self.known_hosts):
            raise TransportError("dputransport:known_hosts")
        return _run(self._run, argv, stdin, timeout, _env())

    def run_root_text(self, script_path: str, args: list[str], stdin: bytes,
                      timeout: float) -> tuple[int, bytes]:
        argv = self.argv(script_path, args)
        if not os.path.isfile(self.known_hosts):
            raise TransportError("dputransport:known_hosts")
        argv.insert(len(argv) - len(args) - 1, "-B")       # python's, just before the script
        return _run_text(argv, stdin, timeout, _env())


class LocalTransport:
    """For tests: the same script and arguments, run locally with the same stdin. Absolute
    paths (the script and every argument starting with "/") are mapped under `prefix`, the fake
    DPU root; `extra_args` (e.g. the script's test-only flag) are appended AFTER the checks, so
    the engine's own arguments are checked exactly as SshTransport checks them. Every call is
    recorded in `calls` (what the engine passed, the argv that ran, the stdin, the env)."""

    def __init__(self, prefix: str = "", python: str = sys.executable,
                 extra_args: list[str] = (), run: Callable | None = None):
        self.prefix, self.python, self.extra_args = prefix.rstrip("/"), python, list(extra_args)
        self._run = run or subprocess.run
        self.calls: list[dict] = []

    def _map(self, value: str) -> str:
        return self.prefix + value if value.startswith("/") else value

    def run_root(self, script_path: str, args: list[str], stdin: bytes,
                 timeout: float) -> tuple[int, dict]:
        check_args(script_path, args)
        argv = [self.python, "-I", self._map(script_path)] + [self._map(a) for a in args] \
            + self.extra_args
        env = _env()
        self.calls.append({"script": script_path, "args": list(args), "argv": argv,
                           "stdin": stdin, "env": env, "timeout": timeout})
        return _run(self._run, argv, stdin, timeout, env)

    def run_root_text(self, script_path: str, args: list[str], stdin: bytes,
                      timeout: float) -> tuple[int, bytes]:
        check_args(script_path, args)
        argv = [self.python, "-I", "-B", self._map(script_path)] \
            + [self._map(a) for a in args] + self.extra_args
        env = _env()
        self.calls.append({"script": script_path, "args": list(args), "argv": argv,
                           "stdin": stdin, "env": env, "timeout": timeout})
        return _run_text(argv, stdin, timeout, env)
