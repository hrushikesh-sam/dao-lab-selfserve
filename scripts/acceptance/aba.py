#!/usr/bin/env python3
"""aba.py - the Phase 9 A -> B -> A run on the real board (B-114-tools; design v1.1 section 10.2).

Run by hand on the controller, with the board booked for testing (scripts/acceptance/README.md):

  1. A books. A's home must equal /etc/skel (else it is a legacy home, E-13: stop, nothing
     written). Over ssh as lab, with A's own key, a known tree is written and the whole home is
     hashed. A ends the slot: exactly one new snapshot must be `saved`.
  2. B books. The home must equal skel, without A's tree. B must be refused A's key.age and must
     not see A's snapshot in the list. B ends the slot.
  3. A books again and restores BEFORE any login (a login may create a file, and a restore
     needs a home that equals skel). The hash of the whole home must be the same as in step 1.

It prints counts, states, ids, public ids, times and hashes. It never prints a token, S, an
identity, an API response body, a file name from the board or the text of an unexpected error.
  * Tokens, private keys and A's identity come from files given by path. Each must be a regular
    file of yours with mode exactly 0600.
  * S: A's key.age (ciphertext) is opened by service.agecli, with the identity on age's stdin.
    S goes only into the body of the restore request, as the B-108b contract says. So the API
    must be https, or http on loopback; proxies are not used and redirects are not followed.

Every slot this run booked is ended, whatever happens. With --admin-token-file, snapshots are
turned on for the setup before the first booking and turned off again at the end, because the
sign-off comes before any enablement. Without it, the flag is never touched.

B-108a and B-108b are called by their contract (task list section 8). A route the API does not
have yet stops the run with "needs B-108a" or "needs B-108b", before anything is booked.

This file also holds what the other acceptance tools share: ToolError, read_private, the board
gate and run_tool.
"""
import argparse
import base64
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LOOPBACK = ("127.0.0.1", "localhost", "::1")
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{20,256}")               # cli.py: secrets.token_urlsafe(32)
CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
PUBLIC_ID_RE = re.compile(r"[0-9a-f]{32}")
NAME_RE = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")
HOST_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")
PUBKEY_RE = re.compile(r"(ssh|ecdsa|sk)-[a-z0-9@.-]+ [A-Za-z0-9+/=]+( [ -~]*)?")
HEX64_RE = re.compile(r"[0-9a-f]{64}")
MAX_BODY = 4 * 1024 * 1024
POLL_SEC = 10
HTTP_TIMEOUT = 60
SSH_TIMEOUT = 300
ENDED = ("released", "quarantined", "failed")
BOOKED_FLAG = "--board-booked-for-testing"


class ToolError(Exception):
    """str() is safe to print: fixed text, ids, states, counts and hashes only."""


class ApiError(ToolError):
    """An HTTP error answer; `status`, and `code` when it has the API's own error shape."""

    def __init__(self, where, status, code):
        super().__init__(f"{where}: HTTP {status}" + (f" ({code})" if code else ""))
        self.status, self.code = status, code


# ---- shared by the acceptance tools -------------------------------------------------------------

def add_board_gate(parser):
    parser.add_argument(BOOKED_FLAG, dest="booked", action="store_true",
                        help="required: the board is booked for this test and nobody else uses it")


def gate_message(booked):
    return None if booked else f"refused: give {BOOKED_FLAG} when the board is booked for testing"


def run_tool(work):
    """Run `work()` and turn every error into one safe line. The exit status: 0 or 1."""
    try:
        work()
        return 0
    except ToolError as e:
        print(f"FAIL: {e}")
    except KeyboardInterrupt:
        print("FAIL: interrupted")
    except Exception as e:                             # noqa: BLE001 - its text may hold a secret
        print(f"FAIL: unexpected {type(e).__name__}")
    return 1


def read_private(path, what, limit=65536):
    """The bytes of a secret file: a regular file (never a link), yours, mode exactly 0600."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        raise ToolError(f"{what}: can't be opened (a link or a missing file?)") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() \
                or stat.S_IMODE(st.st_mode) != 0o600:
            raise ToolError(f"{what}: must be a regular file of yours with mode 0600")
        data = os.read(fd, limit + 1)
    except OSError:
        raise ToolError(f"{what}: can't be read") from None
    finally:
        os.close(fd)
    if len(data) > limit:
        raise ToolError(f"{what}: too large")
    return data


def read_token(path):
    data = read_private(path, "token file", 1024)
    try:
        text = data.decode("ascii").strip()
    except UnicodeDecodeError:
        raise ToolError("token file: not one token") from None
    if not TOKEN_RE.fullmatch(text):
        raise ToolError("token file: not one token") from None
    return text


def ssh_env():
    env = {"PATH": os.environ.get("PATH") or "/usr/bin:/bin", "LC_ALL": "C"}
    if os.environ.get("HOME"):
        env["HOME"] = os.environ["HOME"]
    return env


# ---- the API ------------------------------------------------------------------------------------

class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the token (and S) to another place: never follow one."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def default_opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())


def _json(data):
    try:
        return json.loads(data)
    except (ValueError, RecursionError):
        return None


def error_code(body):
    """The API's own error code, only in its fixed shape, else None."""
    doc = _json(body)
    err = doc.get("error") if isinstance(doc, dict) else None
    code = err.get("code") if isinstance(err, dict) else None
    return code if isinstance(code, str) and CODE_RE.fullmatch(code) else None


def route_missing(status, body):
    """True when the API has no such route: FastAPI's own 404, not the API's not_found."""
    return status == 404 and _json(body) == {"detail": "Not Found"}


class Api:
    """One user's API client. The token is only ever in the Authorization header."""

    def __init__(self, base, token, opener=None):
        try:
            url = urllib.parse.urlsplit(base)
            host, _ = url.hostname, url.port
        except ValueError:
            url, host = None, None
        if url is None or not host or url.username is not None or url.query or url.fragment \
                or url.path not in ("", "/") \
                or not (url.scheme == "https" or (url.scheme == "http" and host in LOOPBACK)):
            raise ToolError("--api: must be https://..., or http:// on loopback (S is sent to it)")
        self._base, self._token = f"{url.scheme}://{url.netloc}", token
        self._opener = opener or default_opener()

    def call(self, method, path, body=None, needs=None, raw=False):
        """The parsed JSON answer (or its bytes with raw). `needs` is the task that adds the
        route, for the message when the API does not have it yet."""
        where = f"{method} {path}"
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self._base + path, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self._token}")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        status, answer = None, b""
        try:
            with self._opener.open(req, timeout=HTTP_TIMEOUT) as r:
                answer = r.read(MAX_BODY + 1)
        except urllib.error.HTTPError as e:
            status = e.code
            try:
                answer = e.read(MAX_BODY)
            except Exception:                          # noqa: BLE001 - the status is enough
                answer = b""
        except Exception as e:                         # noqa: BLE001 - never its text
            raise ToolError(f"{where}: no answer ({type(e).__name__})") from None
        if status is not None:
            if needs and route_missing(status, answer):
                raise ToolError(f"needs {needs}: the API has no {where}") from None
            raise ApiError(where, status, error_code(answer)) from None
        if len(answer) > MAX_BODY:
            raise ToolError(f"{where}: the answer is too large")
        if raw:
            return answer
        doc = _json(answer)
        if doc is None:
            raise ToolError(f"{where}: the answer is not JSON")
        return doc


def field(doc, name, kind, where):
    value = doc.get(name) if isinstance(doc, dict) else None
    if not isinstance(value, kind) or isinstance(value, bool) and kind is int:
        raise ToolError(f"{where}: unexpected answer")
    return value


# ---- the board, as lab --------------------------------------------------------------------------

# Python 3.10 stdlib only: runs on the DPU as lab, `python3 -I -B - <mode> <run id> <home> <skel>`,
# and prints one JSON line of counts or a hash, never a name. Only `write` writes, and only a new
# directory in a home that equals skel.
HOME_SCRIPT = r'''
import hashlib, json, os, stat, sys

LOGIN_FILE = (".cache", "motd.legal-displayed")    # pam_motd may make it (empty) at login


def digest(path):
    h = hashlib.sha256()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def record(top, rel):
    """(path, type, size, mode, content): content is a file's sha256 or a link's target."""
    path = os.path.join(top, rel)
    st = os.lstat(path)
    mode = "%04o" % stat.S_IMODE(st.st_mode)
    if stat.S_ISREG(st.st_mode):
        return (rel, "file", st.st_size, mode, digest(path))
    if stat.S_ISLNK(st.st_mode):
        return (rel, "link", 0, "", os.readlink(path))
    if stat.S_ISDIR(st.st_mode):
        return (rel, "dir", 0, mode, "")
    return (rel, "special", 0, mode, "%o" % stat.S_IFMT(st.st_mode))


def records(top):
    out, todo = [], [""]
    while todo:
        rel = todo.pop()
        for name in os.listdir(os.path.join(top, rel)):
            rec = record(top, os.path.join(rel, name))
            out.append(rec)
            if rec[1] == "dir":
                todo.append(rec[0])
    return out


def manifest_hash(recs):
    h = hashlib.sha256()
    for rec in sorted(tuple(r) for r in recs):
        h.update(json.dumps(rec, ensure_ascii=True).encode("ascii") + b"\n")
    return h.hexdigest()


def same(a, b):
    """Equal as the capture and the restore mean it: names, types and contents; modes don't
    count. A missing or special entry never equals anything."""
    try:
        sa, sb = os.lstat(a), os.lstat(b)
        if stat.S_IFMT(sa.st_mode) != stat.S_IFMT(sb.st_mode):
            return False
        if stat.S_ISREG(sa.st_mode):
            return sa.st_size == sb.st_size and digest(a) == digest(b)
        if stat.S_ISLNK(sa.st_mode):
            return os.readlink(a) == os.readlink(b)
        if stat.S_ISDIR(sa.st_mode):
            names = os.listdir(a)
            return sorted(names) == sorted(os.listdir(b)) and \
                all(same(os.path.join(a, n), os.path.join(b, n)) for n in names)
    except OSError:
        pass
    return False


def login_only(home):
    """True when ~/.cache holds exactly the one empty login file."""
    d = os.path.join(home, LOGIN_FILE[0])
    try:
        st = os.lstat(os.path.join(d, LOGIN_FILE[1]))
        return (stat.S_ISDIR(os.lstat(d).st_mode) and os.listdir(d) == [LOGIN_FILE[1]]
                and stat.S_ISREG(st.st_mode) and st.st_size == 0)
    except OSError:
        return False


def check(home, skel, tree):
    names = set(os.listdir(home)) | set(os.listdir(skel))
    differ = {n for n in names if not same(os.path.join(home, n), os.path.join(skel, n))}
    login = LOGIN_FILE[0] in differ and login_only(home)
    return {"differ": len(differ) - int(login), "login_files": int(login),
            "tree": int(os.path.lexists(os.path.join(home, tree)))}


def blob(seed, size):
    out = b""
    while len(out) < size:
        seed = hashlib.sha256(seed).digest()
        out += seed
    return out[:size]


def write(home, tree):
    """The known tree: the same for the same run id. Returns its entry count, itself included."""
    top = os.path.join(home, tree)
    os.mkdir(top, 0o755)
    os.mkdir(os.path.join(top, "sub"), 0o750)
    files = (("note.txt", 0o644, b"aba\n"), ("private.bin", 0o600, blob(tree.encode(), 65536)),
             ("run.sh", 0o755, b"#!/bin/sh\nexit 0\n"), ("empty", 0o640, b""),
             ("sub/deep.bin", 0o644, blob(b"deep" + tree.encode(), 1 << 20)))
    for rel, mode, data in files:
        fd = os.open(os.path.join(top, rel), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.chmod(os.path.join(top, rel), mode)
    os.chmod(top, 0o755)
    os.chmod(os.path.join(top, "sub"), 0o750)
    os.symlink("note.txt", os.path.join(top, "link"))
    os.link(os.path.join(top, "note.txt"), os.path.join(top, "hard"))
    os.sync()
    return 1 + len(records(top))


def main(argv):
    mode, run_id, home, skel = argv
    tree = "aba-" + run_id
    if mode == "check":
        return check(home, skel, tree)
    if mode == "manifest":
        recs = records(home)
        return {"hash": manifest_hash(recs), "entries": len(recs)}
    if mode == "write":
        if check(home, skel, tree)["differ"]:
            return {"error": "home_not_skel"}
        return {"files": write(home, tree)}
    return {"error": "bad_mode"}


if __name__ == "__main__":
    try:
        answer = main(sys.argv[1:])
    except BaseException:
        answer = {"error": "failed"}
    print(json.dumps(answer))
'''
ANSWERS = {"check": ("differ", "login_files", "tree"), "write": ("files",),
           "manifest": ("hash", "entries")}
BOARD_ERRORS = ("home_not_skel", "bad_mode", "failed")


class HomeShell:
    """HOME_SCRIPT over ssh, as lab, with the reservation's own access and key."""

    def __init__(self, access, key, known_hosts, run=None):
        ok = (isinstance(access, dict) and access.get("login") == "lab"
              and access.get("auth") == "ssh-key" and access.get("live") is True
              and isinstance(access.get("host"), str) and HOST_RE.fullmatch(access["host"]))
        if not ok:
            raise ToolError("the reservation's access is not `lab` with an ssh key in a live slot")
        read_private(key, "ssh key")
        if not os.path.isfile(known_hosts):
            raise ToolError("--known-hosts: no such file")
        self._argv = ["ssh", "-F", "/dev/null", "-o", "BatchMode=yes",
                      "-o", "StrictHostKeyChecking=yes", "-o", "IdentitiesOnly=yes",
                      "-o", f"UserKnownHostsFile={os.path.abspath(known_hosts)}",
                      "-i", os.path.abspath(key), "-l", "lab", access["host"]]
        self._run = run or subprocess.run

    def ask(self, mode, run_id):
        argv = self._argv + ["/usr/bin/python3", "-I", "-B", "-", mode, run_id,
                             "/home/lab", "/etc/skel"]
        try:
            p = self._run(argv, input=HOME_SCRIPT.encode(), stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, timeout=SSH_TIMEOUT, env=ssh_env())
        except (OSError, subprocess.TimeoutExpired):
            raise ToolError(f"{mode} on the board: ssh failed or timed out") from None
        if p.returncode == 255:
            raise ToolError(f"{mode} on the board: ssh failed") from None
        doc = _json(p.stdout)
        if isinstance(doc, dict) and list(doc) == ["error"] and doc["error"] in BOARD_ERRORS:
            raise ToolError(f"{mode} on the board: {doc['error']}")
        if not isinstance(doc, dict) or tuple(doc) != ANSWERS[mode] or not all(
                (isinstance(v, str) and HEX64_RE.fullmatch(v)) if k == "hash"
                else (type(v) is int and v >= 0) for k, v in doc.items()):
            raise ToolError(f"{mode} on the board: bad answer") from None
        return doc


# ---- S ------------------------------------------------------------------------------------------

def unwrap(identity_path, sealed):
    """S, from A's key.age and A's identity. Only the ciphertext is put in a (0600) file."""
    if REPO not in sys.path:
        sys.path.insert(0, REPO)
    from service import agecli
    identity = read_private(identity_path, "identity file")
    with tempfile.TemporaryDirectory(prefix="daolab-aba-") as d:
        path = os.path.join(d, "key.age")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(sealed)
        try:
            return agecli.decrypt_file(identity, path)
        except agecli.AgeError as e:                   # its text is a fixed code
            raise ToolError(f"key.age: {e}") from None


# ---- the run ------------------------------------------------------------------------------------

def pubkey(key_path):
    try:
        with open(key_path + ".pub", encoding="ascii") as fh:
            text = fh.read(8193).strip()
    except (OSError, UnicodeDecodeError):
        raise ToolError("ssh key: can't read its .pub file") from None
    if not PUBKEY_RE.fullmatch(text):
        raise ToolError("ssh key: its .pub file is not one public key")
    return text


class Run:
    def __init__(self, a, say=print):
        self.a, self.say, self.booked, self.flag_on = a, say, [], False
        self.id = secrets.token_hex(8)
        for what, path in (("A's ssh key", a.a_ssh_key), ("B's ssh key", a.b_ssh_key),
                           ("identity file", a.a_identity_file)):
            read_private(path, what)
        self.keys = {"A": a.a_ssh_key, "B": a.b_ssh_key}
        self.pub = {who: pubkey(key) for who, key in self.keys.items()}
        self.api = {"A": Api(a.api, read_token(a.a_token_file)),
                    "B": Api(a.api, read_token(a.b_token_file))}
        self.admin = Api(a.api, read_token(a.admin_token_file)) if a.admin_token_file else None
        self.flag_path = f"/admin/setups/{a.setup}/snapshots"

    def preflight(self):
        ids = {who: field(api.call("GET", "/whoami"), "id", int, "GET /whoami")
               for who, api in self.api.items()}
        if ids["A"] == ids["B"]:
            raise ToolError("A and B must be two different users")
        self.say(f"users: A={ids['A']} B={ids['B']}")
        self.snapshots("A")
        # An empty body can't start a restore: a route that exists refuses it (422).
        try:
            self.api["A"].call("POST", "/reservations/0/restore", {}, needs="B-108b")
        except ApiError as e:
            if e.status != 422 and e.code != "not_found":
                raise
        else:
            raise ToolError("POST /reservations/0/restore: accepted an empty body")

    def snapshots(self, who):
        """{public_id: state} of the user's snapshots on this setup."""
        rows = self.api[who].call("GET", "/snapshots", needs="B-108a")
        if not isinstance(rows, list):
            raise ToolError("GET /snapshots: unexpected answer")
        out = {}
        for row in rows:
            pid = field(row, "public_id", str, "GET /snapshots")
            state = field(row, "state", str, "GET /snapshots")
            if not PUBLIC_ID_RE.fullmatch(pid) or not CODE_RE.fullmatch(state):
                raise ToolError("GET /snapshots: unexpected answer")
            if field(row, "setup", str, "GET /snapshots") == self.a.setup:
                out[pid] = state
        return out

    def poll(self, get, done, what):
        deadline = time.monotonic() + self.a.wait_min * 60
        while True:
            state = field(doc := get(), "state", str, what)
            if state in done:
                return doc, state
            if state in ENDED or state not in ("queued", "provisioning", "ready", "active",
                                               "cleaning", "pending", "running"):
                raise ToolError(f"{what}: {state if CODE_RE.fullmatch(state) else 'bad state'}")
            if time.monotonic() >= deadline:
                raise ToolError(f"{what}: still {state} after {self.a.wait_min} min")
            time.sleep(POLL_SEC)

    def reservation(self, who, rid, done):
        return self.poll(lambda: self.api[who].call("GET", f"/reservations/{rid}"), done,
                         f"reservation {rid}")

    def book(self, who):
        doc = self.api[who].call("POST", "/reservations", {
            "usecase": self.a.usecase, "mode": "asap", "hours": 1, "ssh_pubkey": self.pub[who]})
        rid = field(doc, "id", int, "POST /reservations")
        self.booked.append((who, rid))
        if field(doc, "setup", str, "POST /reservations") != self.a.setup:
            raise ToolError(f"reservation {rid} is not on {self.a.setup}")
        self.say(f"{who} booked reservation {rid}; waiting for it to be active")
        doc, _ = self.reservation(who, rid, ("active",))
        return rid, doc.get("access")

    def shell(self, who, access):
        return HomeShell(access, self.keys[who], self.a.known_hosts)

    def end(self, who, rid):
        """End the slot and wait until it is released; the cleanup job's duration."""
        doc = self.api[who].call("POST", f"/reservations/{rid}/cleanup")
        job = field(doc.get("job") if isinstance(doc, dict) else None, "id", int, "cleanup")
        self.reservation(who, rid, ("released",))
        self.booked.remove((who, rid))
        done = self.api[who].call("GET", f"/jobs/{job}")
        try:
            t0, t1 = (datetime.strptime(done[k], "%Y-%m-%dT%H:%M:%SZ")
                      for k in ("started_at", "finished_at"))
            took = f"cleanup_sec={(t1 - t0).total_seconds():.0f}"
        except (KeyError, TypeError, ValueError):
            took = "cleanup_sec=unknown"
        self.say(f"{who} ended reservation {rid}: released, {took}")

    def first_slot(self):
        before = self.snapshots("A")
        rid, access = self.book("A")
        shell = self.shell("A", access)
        c = shell.ask("check", self.id)
        if c["differ"]:
            raise ToolError(f"A's home has {c['differ']} difference(s) from skel before the test "
                            "(a legacy home, E-13?): nothing was written")
        n = shell.ask("write", self.id)["files"]
        m = shell.ask("manifest", self.id)
        self.say(f"A wrote {n} entries; home entries={m['entries']} manifest={m['hash']}")
        self.end("A", rid)
        new = {p: s for p, s in self.snapshots("A").items() if p not in before}
        if list(new.values()) != ["saved"]:
            raise ToolError(f"expected one new saved snapshot, found {len(new)}: "
                            f"{sorted(new.values())}")
        [pid] = new
        self.say(f"snapshot saved: {pid}")
        return pid, m

    def second_slot(self, pid):
        rid, access = self.book("B")
        c = self.shell("B", access).ask("check", self.id)
        self.say("B differ={differ} login_files={login_files} tree={tree}".format(**c))
        if c["differ"] or c["tree"]:
            raise ToolError("B's home holds more than skel")
        if pid in self.snapshots("B"):
            raise ToolError("B can see A's snapshot")
        try:
            self.api["B"].call("GET", f"/snapshots/{pid}/key.age", needs="B-108a", raw=True)
        except ApiError as e:
            if e.status != 403 and not (e.status == 404 and e.code == "not_found"):
                raise
            self.say(f"B is refused A's key.age: HTTP {e.status}")
        else:
            raise ToolError("B was given A's key.age")
        self.end("B", rid)

    def third_slot(self, pid, first):
        rid, access = self.book("A")
        sealed = self.api["A"].call("GET", f"/snapshots/{pid}/key.age", needs="B-108a", raw=True)
        s = unwrap(self.a.a_identity_file, sealed)
        body = {"public_id": pid, "s_b64": base64.b64encode(s.strip()).decode("ascii")}
        del s
        doc = self.api["A"].call("POST", f"/reservations/{rid}/restore", body, needs="B-108b")
        del body
        job = field(doc, "job_id", int, "restore")
        _, state = self.poll(lambda: self.api["A"].call("GET", f"/jobs/{job}"),
                             ("succeeded", "failed"), f"restore job {job}")
        if state != "succeeded":
            raise ToolError(f"restore job {job}: {state}")
        self.say(f"restore succeeded: job {job}")
        m = self.shell("A", access).ask("manifest", self.id)          # the first login
        equal = m == first
        self.say(f"manifest before and after: {first['hash']} {'=' if equal else '!='} "
                 f"{m['hash']}; entries {first['entries']} and {m['entries']}")
        if not equal:
            raise ToolError("the restored home is not the saved one")
        self.end("A", rid)

    def close(self):
        """End every slot still open, then turn the flag off. True when all of it worked."""
        ok = True
        for who, rid in list(self.booked):
            try:
                state = self.api[who].call("GET", f"/reservations/{rid}").get("state")
                if state == "queued":
                    self.api[who].call("DELETE", f"/reservations/{rid}")
                elif state in ("ready", "active"):
                    self.api[who].call("POST", f"/reservations/{rid}/cleanup")
                elif state not in ("cleaning",) + ENDED:
                    raise ToolError("not ready")
                _, state = self.reservation(who, rid, ENDED)
                self.say(f"reservation {rid}: {state}")
                ok = ok and state == "released"
            except Exception as e:                     # noqa: BLE001 - try the rest too
                ok = False
                why = e if isinstance(e, ToolError) else type(e).__name__
                self.say(f"reservation {rid}: END IT BY HAND ({why})")
        if self.flag_on:
            try:
                self.admin.call("POST", self.flag_path, {"enabled": False}, needs="B-108a")
                self.say(f"snapshots on {self.a.setup}: off")
            except Exception as e:                     # noqa: BLE001
                ok = False
                why = e if isinstance(e, ToolError) else type(e).__name__
                self.say(f"snapshots on {self.a.setup}: TURN THEM OFF BY HAND ({why})")
        return ok

    def run(self):
        self.preflight()
        try:
            if self.admin is not None:
                self.flag_on = True                    # before the call: its answer may be lost
                try:
                    self.admin.call("POST", self.flag_path, {"enabled": True}, needs="B-108a")
                except ApiError as e:
                    self.flag_on = e.status >= 500     # a 4xx is a refusal: nothing to turn off
                    raise
                self.say(f"snapshots on {self.a.setup}: on")
            pid, manifest = self.first_slot()
            self.second_slot(pid)
            self.third_slot(pid, manifest)
        except BaseException:
            self.close()
            raise
        if not self.close():
            raise ToolError("the checks passed, but the clean-up above did not")
        self.say("A->B->A: PASS")


def parser():
    p = argparse.ArgumentParser(description="The A->B->A acceptance run (see README.md).")
    add_board_gate(p)
    p.add_argument("--api", required=True, help="https://..., or http:// on loopback")
    p.add_argument("--setup", required=True)
    p.add_argument("--usecase", required=True)
    for name in ("a-token-file", "b-token-file", "a-ssh-key", "b-ssh-key", "a-identity-file"):
        p.add_argument(f"--{name}", required=True, help="a 0600 file")
    p.add_argument("--known-hosts", required=True, help="with the board's host key")
    p.add_argument("--admin-token-file", help="a 0600 file: turn snapshots on, and off at the end")
    p.add_argument("--wait-min", type=int, default=90, help="the longest wait for one state")
    return p


def main(argv=None):
    a = parser().parse_args(argv)
    refused = gate_message(a.booked)
    if refused:
        print(refused)
        return 2
    if not NAME_RE.fullmatch(a.setup) or not NAME_RE.fullmatch(a.usecase):
        print("refused: --setup and --usecase are lowercase names")
        return 2
    return run_tool(lambda: Run(a).run())


if __name__ == "__main__":
    sys.exit(main())
