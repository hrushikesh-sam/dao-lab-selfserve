"""B-114-tools: the Phase 9 acceptance tooling (scripts/acceptance/), its pure parts, with fakes.

Nothing here reaches a board or a real API: HTTP goes to a fake opener (or the real app in
process), ssh is a fake, and the plants only ever run on a fake board under tmp_path. Fake
tokens and the fake S are built at runtime from parts.
"""
import ast
import base64
import importlib
import io
import json
import os
import re
import stat
import subprocess
import sys
import types
import urllib.error

import pytest

from service import agecli

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ACC = os.path.join(ROOT, "scripts", "acceptance")
SIGNOFF = os.path.join(ROOT, "docs", "acceptance", "p9-signoff.md")
TOKEN_A, TOKEN_B, TOKEN_ADMIN = ("tok" + c * 40 for c in "ABC")
CANARY = "AGE-SECRET-" + "KEY-1" + "Q" * 58
PID = "ab" * 16
RUN_ID = "0123456789abcdef"
CLASSES = ("identity", "sudo", "ssh", "sched", "boot", "bin", "kmod", "mount", "proc", "tmp",
           "daolab")
MOCK_ONLY = ("boot", "kmod")                                            # Q-PLANTS
GROUPS = ("challenge", "ticket", "save", "restore", "tripwire", "lifecycle", "dashboard",
          "platform")

# The test files that existed at the Phase 8 gate base (40ebd6d). CLOSED: every other test file
# must be in a group of scripts/acceptance/mock_suite.sh.
BEFORE_PHASE_8 = frozenset(f"tests/test_{n}.py" for n in (
    "access ansible_runner api api_health api_internal app_exporter backup catalog cleanup_flow "
    "cli_users concurrency config daolab_keys daolab_seed dashboard_e2e deploy_access e2e_tb01 "
    "engine engine_health fixtures force_clean health ipam jobs migrations mock_api orphans otel "
    "playbooks recovery reservation_states runner scheduler showcase_api vms xo_client").split())


def load(name):
    """scripts/acceptance/<name>.py, imported the way running it as a script would."""
    path = os.path.join(ACC, f"{name}.py")
    assert os.path.isfile(path), f"scripts/acceptance/{name}.py does not exist"
    sys.path.insert(0, ACC)
    try:
        return importlib.import_module(name)
    finally:
        sys.path.remove(ACC)


def private(path, text, mode=0o600):
    path.write_text(text)
    os.chmod(path, mode)
    return str(path)


# ---- mock_suite.sh ------------------------------------------------------------------------------

def suite(*args, env=None):
    path = os.path.join(ACC, "mock_suite.sh")
    assert os.path.isfile(path), "scripts/acceptance/mock_suite.sh does not exist"
    return subprocess.run(["bash", path, *args], capture_output=True, text=True, timeout=60,
                          env=env)


def listed():
    r = suite("--list")
    assert r.returncode == 0, r.stderr
    return [line.split(" ") for line in r.stdout.splitlines()]


def all_test_files():
    out = set()
    for d in ("tests", "tests/dpu"):
        out |= {f"{d}/{n}" for n in os.listdir(os.path.join(ROOT, d))
                if n.startswith("test_") and n.endswith(".py")}
    return out


def uncovered(files, in_groups):
    return sorted(set(files) - BEFORE_PHASE_8 - set(in_groups))


def test_the_groups_are_the_ten_one_groups_and_every_listed_file_exists():
    rows = listed()
    assert list(dict.fromkeys(g for g, _ in rows)) == list(GROUPS)
    files = [f for _, f in rows]
    assert len(files) == len(set(files)), "a file is in two groups"
    assert [f for f in files if not os.path.isfile(os.path.join(ROOT, f))] == []


def test_every_phase_8_test_file_is_in_a_group():
    missing = uncovered(all_test_files(), [f for _, f in listed()])
    assert missing == [], f"add these to a group in scripts/acceptance/mock_suite.sh: {missing}"


def test_a_new_test_file_in_no_group_is_reported():
    files = all_test_files() | {"tests/test_new_p8.py", "tests/dpu/test_new_p8.py"}
    assert uncovered(files, [f for _, f in listed()]) == \
        ["tests/dpu/test_new_p8.py", "tests/test_new_p8.py"]


def stub_venv(path, summary, rc=0):
    """A venv whose python records its argv, PATH and pin, then prints a pytest summary line."""
    bin_dir = path / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "python").write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then echo "Python 3.12.0"; exit 0; fi\n'
        f'echo "$DAOLAB_TEST_ANSIBLE_PLAYBOOK|${{PATH%%:*}}|$*" >> "{path}/calls"\n'
        f'echo "{summary}"\nexit {rc}\n')
    (bin_dir / "ansible-playbook").write_text("#!/bin/sh\necho 'ansible-playbook [core 2.0.0]'\n")
    for n in ("python", "ansible-playbook"):
        os.chmod(bin_dir / n, 0o755)
    return str(path)


def test_the_table_has_both_venvs_and_each_run_pins_its_own_ansible(tmp_path):
    one = stub_venv(tmp_path / "one", "3 passed, 1 skipped in 0.10s")
    two = stub_venv(tmp_path / "two", "5 passed in 61.00s (0:01:01)")
    r = suite("--venv", one, "--venv", two, "--logs", str(tmp_path / "logs"))
    assert r.returncode == 0, r.stdout + r.stderr
    rows = [line.split() for line in r.stdout.splitlines() if line.split()[:1]
            and line.split()[0] in GROUPS]
    assert [x[0] for x in rows] == [g for g in GROUPS for _ in (one, two)]
    assert all(x[2:] == (["3", "0", "1", "ok"] if x[1] == one else ["5", "0", "0", "ok"])
               for x in rows)
    for venv in (one, two):
        with open(os.path.join(venv, "calls")) as fh:
            calls = fh.read().splitlines()
        assert len(calls) == len(GROUPS)
        for c in calls:
            pin, first, argv = c.split("|", 2)
            assert pin == f"{venv}/bin/ansible-playbook" and first == f"{venv}/bin"
            assert argv.startswith("-m pytest ")
    assert "quotas: not tested" in r.stdout and "B-108a" in r.stdout


@pytest.mark.parametrize("summary,rc,row", [
    ("1 failed, 2 passed, 1 error in 0.10s", 1, ["2", "2", "0", "FAIL"]),
    ("no tests ran in 0.01s", 5, ["0", "0", "0", "FAIL"]),
    ("3 passed in 0.10s", 1, ["3", "0", "0", "FAIL"]),                # the exit status counts
    ("crashed", 0, ["0", "0", "0", "FAIL"])])                        # so does a missing summary
def test_a_bad_group_run_fails_the_suite(tmp_path, summary, rc, row):
    venv = stub_venv(tmp_path / "v", summary, rc)
    r = suite("--venv", venv, "--logs", str(tmp_path / "logs"))
    assert r.returncode == 1
    rows = [x.split() for x in r.stdout.splitlines() if x.startswith("challenge")]
    assert [x[2:] for x in rows] == [row]


# ---- files that hold a secret ---------------------------------------------------------------------

@pytest.mark.parametrize("mode", [0o644, 0o640, 0o660, 0o400, 0o700, 0o604])
def test_a_token_file_must_be_exactly_0600(tmp_path, mode):
    aba = load("aba")
    path = private(tmp_path / "t", TOKEN_A + "\n", mode)
    with pytest.raises(aba.ToolError) as e:
        aba.read_token(path)
    assert "0600" in str(e.value) and TOKEN_A not in str(e.value)


def test_a_0600_token_file_is_read_and_a_link_or_dir_is_refused(tmp_path):
    aba = load("aba")
    path = private(tmp_path / "t", TOKEN_A + "\n")
    assert aba.read_token(path) == TOKEN_A
    os.symlink(path, tmp_path / "link")
    os.mkdir(tmp_path / "d", 0o600)
    for bad in ("link", "d", "absent"):
        with pytest.raises(aba.ToolError):
            aba.read_token(str(tmp_path / bad))


@pytest.mark.parametrize("text", ["", "short", TOKEN_A + "\nX: y", TOKEN_A + " x", "é" * 40])
def test_a_token_of_an_odd_shape_is_refused_without_an_echo(tmp_path, text):
    aba = load("aba")
    path = private(tmp_path / "t", text)
    with pytest.raises(aba.ToolError) as e:
        aba.read_token(path)
    assert str(e.value) == "token file: not one token" and e.value.__suppress_context__


# ---- the API client ---------------------------------------------------------------------------------

class Reply(io.BytesIO):
    def __init__(self, status, body):
        super().__init__(body if isinstance(body, bytes) else json.dumps(body).encode())
        self.status = status


class Opener:
    def __init__(self, status, body):
        self.status, self.body, self.seen = status, body, []

    def open(self, req, timeout=None):
        self.seen.append(req)
        if self.status >= 300:
            body = self.body if isinstance(self.body, bytes) else json.dumps(self.body).encode()
            raise urllib.error.HTTPError(req.full_url, self.status, "x", {}, io.BytesIO(body))
        return Reply(self.status, self.body)


@pytest.mark.parametrize("task", ["B-108a", "B-108b"])
def test_a_missing_route_says_which_task_it_needs(task):
    aba = load("aba")
    client = aba.Api("http://127.0.0.1:1", TOKEN_A, Opener(404, {"detail": "Not Found"}))
    with pytest.raises(aba.ToolError) as e:
        client.call("GET", "/snapshots", needs=task)
    assert str(e.value) == f"needs {task}: the API has no GET /snapshots"


def test_the_api_s_own_404_is_not_a_missing_route():
    aba = load("aba")
    body = {"error": {"code": "not_found", "message": TOKEN_A, "detail": {}}}
    client = aba.Api("http://127.0.0.1:1", TOKEN_A, Opener(404, body))
    with pytest.raises(aba.ToolError) as e:
        client.call("GET", "/snapshots", needs="B-108a")
    assert str(e.value) == "GET /snapshots: HTTP 404 (not_found)"


def test_both_kinds_of_404_from_the_real_app(api_env):
    """The real API's answers, so the rule above can't drift from FastAPI's."""
    aba = load("aba")
    missing = api_env.client.get("/no-such-route-b114")
    assert missing.status_code == 404 and aba.route_missing(404, missing.content)
    own = api_env.client.get("/reservations/999999",
                             headers={"Authorization": f"Bearer {api_env.user_token}"})
    assert own.status_code == 404 and not aba.route_missing(404, own.content)
    assert aba.error_code(own.content) == "not_found"


@pytest.mark.parametrize("body", [CANARY.encode(), {"error": {"code": CANARY}}, {"error": 3},
                                  b"\xff\xfe", [CANARY]])
def test_an_error_body_is_never_shown(body):
    aba = load("aba")
    client = aba.Api("http://127.0.0.1:1", TOKEN_A, Opener(500, body))
    with pytest.raises(aba.ToolError) as e:
        client.call("POST", "/x", {"s_b64": "y"})
    assert str(e.value) == "POST /x: HTTP 500" and e.value.__suppress_context__


@pytest.mark.parametrize("url,ok", [
    ("http://127.0.0.1:8080", True), ("http://localhost:8080/", True), ("http://[::1]:80", True),
    ("https://lab.example", True), ("http://10.0.0.5:8080", False), ("ftp://localhost", False),
    ("http://localhost@10.0.0.5", False), ("localhost:8080", False), ("http://127.0.0.1/x?y", False)])
def test_plain_http_only_on_loopback(url, ok):
    aba = load("aba")
    if ok:
        assert aba.Api(url, TOKEN_A, Opener(200, {})).call("GET", "/whoami") == {}
        return
    with pytest.raises(aba.ToolError):
        aba.Api(url, TOKEN_A, Opener(200, {}))


def test_the_default_opener_follows_no_redirect_and_uses_no_proxy(monkeypatch):
    aba = load("aba")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    opener = aba.default_opener()
    assert not [h for h in opener.handlers
                if type(h).__name__ == "ProxyHandler" and getattr(h, "proxies", {})]
    [redirect] = [h for h in opener.handlers if isinstance(h, aba.NoRedirect)]
    assert redirect.redirect_request(None, None, 302, "", {}, "http://x") is None


# ---- the board gate ---------------------------------------------------------------------------------

def no_io(monkeypatch):
    def stop(*a, **k):
        raise AssertionError("it must refuse before doing anything")
    monkeypatch.setattr(subprocess, "run", stop)
    monkeypatch.setattr(subprocess, "Popen", stop)
    monkeypatch.setattr(os, "open", stop)


def aba_args(tmp_path):
    d = str(tmp_path)
    return ["--api", "http://127.0.0.1:1", "--usecase", "vpp", "--setup", "tb-01",
            "--a-token-file", d + "/a", "--b-token-file", d + "/b", "--a-ssh-key", d + "/ka",
            "--b-ssh-key", d + "/kb", "--a-identity-file", d + "/ia", "--known-hosts", d + "/kh"]


def test_aba_refuses_without_the_booked_flag(tmp_path, monkeypatch, capsys):
    aba = load("aba")
    no_io(monkeypatch)
    assert aba.main(aba_args(tmp_path)) == 2
    assert "--board-booked-for-testing" in capsys.readouterr().out


@pytest.mark.parametrize("action", ["run", "hold", "recover"])
def test_the_plant_matrix_refuses_without_the_booked_flag(tmp_path, monkeypatch, capsys, action):
    pm = load("plant_matrix")
    no_io(monkeypatch)
    assert pm.main([action, "--log", str(tmp_path / "log")]) == 2
    assert "--board-booked-for-testing" in capsys.readouterr().out
    assert not (tmp_path / "log").exists()


# ---- what runs on the board as lab ------------------------------------------------------------------

def home_script():
    ns = {"__name__": "home_script"}
    exec(compile(load("aba").HOME_SCRIPT, "home_script", "exec"), ns)
    return types.SimpleNamespace(**ns)


def ask(home, skel, mode, run_id=RUN_ID):
    p = subprocess.run([sys.executable, "-I", "-B", "-", mode, run_id, str(home), str(skel)],
                       input=load("aba").HOME_SCRIPT.encode(), capture_output=True, timeout=60)
    assert p.stderr == b""
    return json.loads(p.stdout)


@pytest.fixture
def homes(tmp_path):
    for name in ("skel", "home"):
        (tmp_path / name).mkdir()
        (tmp_path / name / ".bashrc").write_text("# rc\n")
    return tmp_path / "home", tmp_path / "skel"


def test_the_manifest_hash_does_not_depend_on_the_order():
    hs = home_script()
    recs = [("a", "file", 1, "0644", "00"), ("b", "dir", 0, "0755", ""), ("c", "link", 0, "", "x")]
    assert hs.manifest_hash(recs) == hs.manifest_hash(recs[::-1])
    assert re.fullmatch(r"[0-9a-f]{64}", hs.manifest_hash(recs))


@pytest.mark.parametrize("field,value", [(0, "z"), (1, "dir"), (2, 2), (3, "0600"), (4, "11")])
def test_the_manifest_hash_sees_every_field(field, value):
    hs = home_script()
    rec = ["a", "file", 1, "0644", "00"]
    changed = list(rec)
    changed[field] = value
    assert hs.manifest_hash([tuple(rec)]) != hs.manifest_hash([tuple(changed)])


def test_the_manifest_of_a_real_tree_sees_modes_content_and_links(homes):
    home, skel = homes
    n = ask(home, skel, "write")["files"]
    first = ask(home, skel, "manifest")
    assert n > 5 and first == ask(home, skel, "manifest") and first["entries"] == n + 1
    f = home / f"aba-{RUN_ID}" / "private.bin"
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    os.chmod(f, 0o640)
    assert ask(home, skel, "manifest")["hash"] != first["hash"]
    os.chmod(f, 0o600)
    assert ask(home, skel, "manifest") == first
    f.write_bytes(b"\0" + f.read_bytes()[1:])
    assert ask(home, skel, "manifest")["hash"] != first["hash"]


def test_write_makes_the_same_tree_for_the_same_run_id(homes, tmp_path):
    home, skel = homes
    other = tmp_path / "home2"
    other.mkdir()
    (other / ".bashrc").write_text("# rc\n")
    ask(home, skel, "write")
    ask(other, skel, "write")
    assert ask(home, skel, "manifest") == ask(other, skel, "manifest")


def test_check_counts_what_is_not_skel_and_never_names_it(homes):
    home, skel = homes
    assert ask(home, skel, "check") == {"differ": 0, "login_files": 0, "tree": 0}
    (home / ".cache").mkdir()
    (home / ".cache" / "motd.legal-displayed").write_text("")
    assert ask(home, skel, "check") == {"differ": 0, "login_files": 1, "tree": 0}
    (home / ".cache" / "other").write_text("")
    assert ask(home, skel, "check") == {"differ": 1, "login_files": 0, "tree": 0}
    (home / ".bashrc").write_text("# changed\n")
    assert ask(home, skel, "check")["differ"] == 2
    (home / ".bashrc").unlink()
    assert ask(home, skel, "check")["differ"] == 2


def test_write_refuses_a_home_that_is_not_skel(homes):
    home, skel = homes
    (home / "legacy").write_text("a user's file")
    assert ask(home, skel, "write") == {"error": "home_not_skel"}
    assert sorted(p.name for p in home.iterdir()) == [".bashrc", "legacy"]


def test_ssh_is_strict_uses_only_the_given_key_and_sends_fixed_words(tmp_path):
    aba = load("aba")
    key, hosts = private(tmp_path / "k", "x"), private(tmp_path / "kh", "x")
    seen = {}

    def run(argv, **kw):
        seen.update(argv=argv, **kw)
        return types.SimpleNamespace(returncode=0, stdout=b'{"hash": "%s", "entries": 2}\n'
                                     % (b"0" * 64))

    access = {"login": "lab", "host": "10.0.0.9", "auth": "ssh-key", "live": True}
    shell = aba.HomeShell(access, key, hosts, run=run)
    assert shell.ask("manifest", RUN_ID) == {"hash": "0" * 64, "entries": 2}
    argv = seen["argv"]
    assert argv[:3] == ["ssh", "-F", "/dev/null"]
    for opt in ("BatchMode=yes", "StrictHostKeyChecking=yes", "IdentitiesOnly=yes",
                f"UserKnownHostsFile={hosts}"):
        assert argv[argv.index(opt) - 1] == "-o"
    assert argv[-9:] == ["10.0.0.9", "/usr/bin/python3", "-I", "-B", "-", "manifest", RUN_ID,
                         "/home/lab", "/etc/skel"]
    assert seen["input"] == aba.HOME_SCRIPT.encode()
    assert set(seen["env"]) <= {"PATH", "HOME", "LC_ALL"}


@pytest.mark.parametrize("change", [{"login": "root"}, {"host": "-oProxyCommand=x"},
                                    {"host": "a b"}, {"auth": "password"}, {"live": False}])
def test_odd_access_details_are_refused(tmp_path, change):
    aba = load("aba")
    access = {"login": "lab", "host": "10.0.0.9", "auth": "ssh-key", "live": True, **change}
    with pytest.raises(aba.ToolError):
        aba.HomeShell(access, private(tmp_path / "k", "x"), private(tmp_path / "kh", "x"))


@pytest.mark.parametrize("out", [b"", b"secret text\n", b'{"hash": "zz", "entries": 1}\n',
                                 b'{"hash": "%s"}\n' % (b"0" * 64), b'{"error": "SECRET"}\n'])
def test_an_odd_answer_from_the_board_is_never_shown(tmp_path, out):
    aba = load("aba")
    access = {"login": "lab", "host": "h", "auth": "ssh-key", "live": True}
    shell = aba.HomeShell(access, private(tmp_path / "k", "x"), private(tmp_path / "kh", "x"),
                          run=lambda *a, **k: types.SimpleNamespace(returncode=0, stdout=out))
    with pytest.raises(aba.ToolError) as e:
        shell.ask("manifest", RUN_ID)
    assert str(e.value) == "manifest on the board: bad answer"


# ---- the A -> B -> A flow ---------------------------------------------------------------------------

class Lab:
    """A fake API and board for one A->B->A run. `log` is every call, in order."""

    def __init__(self, aba):
        self.aba, self.log, self.res, self.saved = aba, [], {}, []
        self.hashes = ["1" * 64, "1" * 64]
        self.checks = [{"differ": 0, "login_files": 0, "tree": 0},
                       {"differ": 0, "login_files": 1, "tree": 0}]
        self.b_key_status, self.job_state, self.missing, self.posted = 403, "succeeded", (), None

    def client(self, who):
        lab = self

        class Client:
            def call(self, method, path, body=None, needs=None, raw=False):
                return lab.answer(who, method, path, body, needs, raw)
        return Client()

    def answer(self, who, method, path, body, needs, raw):
        self.log.append((who, method, path))
        if path in self.missing:
            raise self.aba.ToolError(f"needs {needs}: the API has no {method} {path}")
        if path == "/whoami":
            return {"id": {"A": 1, "B": 2, "admin": 9}[who], "role": "admin" if who == "admin"
                    else "user"}
        if path == "/reservations/0/restore":
            raise self.aba.ApiError("x", 422, "validation_error")
        if path == "/snapshots":
            return [{"public_id": p, "state": "saved", "setup": "tb-01"} for p in self.saved] \
                if who == "A" else []
        if path == "/reservations":
            rid = len(self.res) + 1
            self.res[rid] = "active"
            assert body["usecase"] == "vpp" and body["ssh_pubkey"].startswith("ssh-ed25519 ")
            return {"id": rid, "setup": "tb-01", "state": "queued"}
        m = re.fullmatch(r"/reservations/(\d+)(/cleanup|/restore)?", path)
        if m:
            rid = int(m.group(1))
            if m.group(2) == "/cleanup":
                self.res[rid] = "released"
                if who == "A" and not self.saved:
                    self.saved.append(PID)
                return {"job": {"id": 70 + rid}}
            if m.group(2) == "/restore":
                self.posted = body
                return {"job_id": 5}
            return {"id": rid, "state": self.res[rid], "setup": "tb-01",
                    "access": {"login": "lab", "host": "h", "auth": "ssh-key", "live": True}}
        if path.endswith("/key.age"):
            if who == "B":
                raise self.aba.ApiError("x", self.b_key_status, "forbidden")
            return b"sealed"
        if path.startswith("/jobs/"):
            return {"id": int(path[6:]), "state": self.job_state, "error": CANARY,
                    "started_at": "2026-12-01T00:00:00Z", "finished_at": "2026-12-01T00:01:30Z"}
        assert path == "/admin/setups/tb-01/snapshots"
        self.log.append(("flag", body["enabled"]))
        return {}

    def shell(self, access, key):
        who = "A" if key.endswith("ka") else "B"
        lab = self

        class Shell:
            def ask(self, mode, run_id):
                lab.log.append((who, "ssh", mode))
                return {"check": lambda: lab.checks.pop(0), "write": lambda: {"files": 8},
                        "manifest": lambda: {"hash": lab.hashes.pop(0), "entries": 9}}[mode]()
        return Shell()


@pytest.fixture
def lab(tmp_path, monkeypatch, capsys):
    aba = load("aba")
    lab = Lab(aba)
    for n, tok in (("a", TOKEN_A), ("b", TOKEN_B), ("adm", TOKEN_ADMIN)):
        private(tmp_path / n, tok + "\n")
    for n in ("ka", "kb", "ia"):
        private(tmp_path / n, "fake\n")
        private(tmp_path / f"{n}.pub", "ssh-ed25519 AAAA x\n", 0o644)
    private(tmp_path / "kh", "h ssh-ed25519 AAAA\n")
    who = {TOKEN_A: "A", TOKEN_B: "B", TOKEN_ADMIN: "admin"}
    monkeypatch.setattr(aba, "Api", lambda url, token: lab.client(who[token]))
    monkeypatch.setattr(aba, "HomeShell", lambda access, key, hosts: lab.shell(access, key))
    monkeypatch.setattr(aba, "unwrap", lambda path, sealed: CANARY.encode() + b"\n")
    monkeypatch.setattr(aba.time, "sleep", lambda s: None)
    lab.args = aba_args(tmp_path) + ["--board-booked-for-testing"]
    lab.admin = ["--admin-token-file", str(tmp_path / "adm")]
    return lab


def test_a_to_b_to_a_passes_and_restores_before_any_login(lab, capsys, caplog):
    assert lab.aba.main(lab.args) == 0
    out = capsys.readouterr().out
    assert f"snapshot saved: {PID}" in out and "B differ=0 login_files=1 tree=0" in out
    assert "cleanup_sec=90" in out and "restore succeeded" in out
    assert "manifest before and after: " + "1" * 64 + " = " + "1" * 64 in out
    assert out.rstrip().endswith("A->B->A: PASS")
    steps = [x for x in lab.log if x[1] == "ssh" or x[2:] == ("/reservations/3/restore",)]
    assert steps == [("A", "ssh", "check"), ("A", "ssh", "write"), ("A", "ssh", "manifest"),
                     ("B", "ssh", "check"), ("A", "POST", "/reservations/3/restore"),
                     ("A", "ssh", "manifest")]
    assert set(lab.res.values()) == {"released"}                        # every slot was ended
    # S and the tokens: only in the restore body
    assert base64.b64decode(lab.posted["s_b64"]) == CANARY.encode()
    assert lab.posted["public_id"] == PID
    for secret in (CANARY, TOKEN_A, TOKEN_B, lab.posted["s_b64"]):
        assert secret not in out and secret not in caplog.text
        assert secret not in repr(lab.log)


@pytest.mark.parametrize("what", ["hash", "b_differ", "b_tree", "b_key", "legacy", "restore"])
def test_each_failure_stops_the_run_and_ends_the_slots(lab, capsys, what):
    if what == "hash":
        lab.hashes[1] = "2" * 64
    elif what == "b_differ":
        lab.checks[1] = {"differ": 1, "login_files": 0, "tree": 0}
    elif what == "b_tree":
        lab.checks[1] = {"differ": 0, "login_files": 0, "tree": 1}
    elif what == "b_key":
        lab.b_key_status = 500                          # only a 403 or the API's 404 is isolation
    elif what == "legacy":
        lab.checks[0] = {"differ": 2, "login_files": 0, "tree": 0}
    else:
        lab.job_state = "failed"
    assert lab.aba.main(lab.args) == 1
    out = capsys.readouterr().out
    assert "FAIL" in out and "PASS" not in out and CANARY not in out
    assert set(lab.res.values()) <= {"released"}
    if what == "legacy":                                # E-13: nothing was written
        assert ("A", "ssh", "write") not in lab.log


@pytest.mark.parametrize("path,task", [("/snapshots", "B-108a"),
                                       ("/reservations/0/restore", "B-108b")])
def test_missing_routes_are_found_before_anything_is_booked(lab, capsys, path, task):
    lab.missing = (path,)
    assert lab.aba.main(lab.args + lab.admin) == 1
    assert f"needs {task}" in capsys.readouterr().out
    assert ("A", "POST", "/reservations") not in lab.log
    assert not [x for x in lab.log if x[0] == "flag"]


@pytest.mark.parametrize("ok", [True, False])
def test_the_flag_is_on_for_the_run_and_off_after_it_even_on_a_failure(lab, ok):
    if not ok:
        lab.hashes[1] = "2" * 64
    assert lab.aba.main(lab.args + lab.admin) == (0 if ok else 1)
    assert [x for x in lab.log if x[0] == "flag"] == [("flag", True), ("flag", False)]
    assert lab.log[-1] == ("flag", False)


def test_the_two_users_must_differ(lab, capsys):
    i = lab.args.index("--b-token-file")
    lab.args[i + 1] = lab.args[lab.args.index("--a-token-file") + 1]
    assert lab.aba.main(lab.args) == 1
    assert "two different users" in capsys.readouterr().out
    assert ("A", "POST", "/reservations") not in lab.log


def test_an_unexpected_error_shows_only_its_type(lab, monkeypatch, capsys):
    def boom(path, sealed):
        raise ValueError(CANARY)
    monkeypatch.setattr(lab.aba, "unwrap", boom)
    assert lab.aba.main(lab.args) == 1
    captured = capsys.readouterr()
    assert "unexpected ValueError" in captured.out
    assert CANARY not in captured.out + captured.err


@pytest.mark.requires_age
def test_unwrap_keeps_s_out_of_argv_env_and_files(tmp_path, monkeypatch, caplog):
    aba = load("aba")
    identity, recipient = agecli.keygen()
    s, _ = agecli.keygen()
    sealed = agecli.encrypt_to(recipient, s)
    path = private(tmp_path / "id", identity.decode())
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setattr(aba.tempfile, "tempdir", str(work))
    seen, real = [], subprocess.run

    def run(argv, **kw):
        files = b"".join(p.read_bytes() for p in work.rglob("*") if p.is_file())
        seen.append((list(argv), dict(kw.get("env") or os.environ), files))
        return real(argv, **kw)

    monkeypatch.setattr(subprocess, "run", run)
    assert aba.unwrap(path, sealed) == s
    assert len(seen) >= 1 and list(work.iterdir()) == []
    for secret in (s.strip(), identity.strip()):
        for argv, env, files in seen:
            assert secret.decode() not in repr(argv) + repr(env) and secret not in files
        assert secret.decode() not in caplog.text


# ---- the plant matrix --------------------------------------------------------------------------------

class FakeBoard:
    """Records every action; `there` is what is planted now."""

    def __init__(self, log_path=None):
        self.log_path, self.calls, self.there, self.fail = log_path, [], [], {}
        self.extra = []

    def agent(self, action, cls, name):
        if action == "plant" and self.log_path:
            with open(self.log_path) as fh:             # the line is on disk before the plant
                last = json.loads(fh.read().splitlines()[-1])
            assert (last["event"], last["class"], last["name"]) == ("plant", cls, name)
        self.calls.append((action, cls, name))
        left = self.fail.get((action, cls), 0)
        if left:
            self.fail[(action, cls)] = left - 1
            if action == "plant":
                self.there.append((cls, name))          # the answer was lost, not the plant
            raise load("aba").ToolError("board: lost")
        if action == "plant":
            self.there.append((cls, name))
            return "planted"
        if (cls, name) in self.there:
            self.there.remove((cls, name))
            return "removed"
        return "absent"

    def check(self):
        self.calls.append(("check",))
        found = [c for c, _ in self.there]
        return [f"tripwire:{c}:{found.count(c)}" for c in CLASSES if c in found] + self.extra


@pytest.fixture
def matrix(tmp_path, monkeypatch):
    pm = load("plant_matrix")
    monkeypatch.setattr(pm.time, "sleep", lambda s: None)
    path = str(tmp_path / "plants.log")
    return pm, pm.PlantLog(path), FakeBoard(path)


def test_the_real_classes_are_all_but_boot_and_kmod():
    pm = load("plant_matrix")
    assert pm.CLASSES == CLASSES and pm.MOCK_ONLY == MOCK_ONLY
    assert pm.REAL_CLASSES == tuple(c for c in CLASSES if c not in MOCK_ONLY)


def test_every_plant_is_logged_first_found_and_then_removed(matrix):
    pm, log, board = matrix
    pm.run_matrix(board, log, pm.REAL_CLASSES, lambda line: None)
    assert board.there == [] and log.open_plants() == []
    assert board.calls[0] == ("check",)
    pairs = [c for c in board.calls if c != ("check",)]
    assert [(a, c) for a, c, _ in pairs] == \
        [(a, c) for c in pm.REAL_CLASSES for a in ("plant", "unplant")]
    for planted, removed in zip(pairs[::2], pairs[1::2]):
        assert planted[1:] == removed[1:]
    assert board.calls.count(("check",)) == 1 + 2 * len(pm.REAL_CLASSES)
    assert stat.S_IMODE(os.stat(log.path).st_mode) == 0o600
    assert len({n for _, _, n in pairs}) == len(pm.REAL_CLASSES)


def test_a_lost_plant_answer_still_gets_its_unplant_and_stops_the_matrix(matrix):
    pm, log, board = matrix
    board.fail[("plant", "sudo")] = 1
    with pytest.raises(load("aba").ToolError):
        pm.run_matrix(board, log, pm.REAL_CLASSES, lambda line: None)
    assert board.there == [] and log.open_plants() == []
    assert "ssh" not in [c[1] for c in board.calls if len(c) == 3]      # the class after sudo


def test_a_plant_that_may_still_arrive_stays_open_for_recover(matrix):
    """Its answer was lost and it is not there (yet): "absent" must not close it."""
    pm, log, board = matrix
    real = board.agent

    def agent(action, cls, name):
        if action == "plant":
            raise load("aba").ToolError("board: no connection, or it timed out")
        return real(action, cls, name)

    board.agent = agent
    with pytest.raises(load("aba").ToolError) as e:
        pm.run_matrix(board, log, ("sudo",), lambda line: None)
    assert "recover" in str(e.value)
    [item] = log.open_plants()
    board.there.append(item)                               # it arrives late
    pm.recover(board, log, lambda line: None)
    assert board.there == [] and log.open_plants() == []


def test_a_plant_the_board_refused_is_closed_by_absent(matrix):
    pm, log, board = matrix
    real = board.agent

    def agent(action, cls, name):
        if action == "plant":
            raise pm.Refused("board: no_dir")
        return real(action, cls, name)

    board.agent = agent
    with pytest.raises(pm.Refused):
        pm.run_matrix(board, log, ("sudo",), lambda line: None)
    assert log.open_plants() == []


def test_ctrl_c_during_the_check_still_unplants(matrix):
    pm, log, board = matrix
    real = board.check

    def check():
        if board.there:
            raise KeyboardInterrupt
        return real()

    board.check = check
    with pytest.raises(KeyboardInterrupt):
        pm.run_matrix(board, log, ("sudo",), lambda line: None)
    assert board.there == [] and log.open_plants() == []


def test_a_failing_unplant_is_retried_then_left_open_for_recover(matrix):
    pm, log, board = matrix
    board.fail[("unplant", "identity")] = pm.UNPLANT_TRIES - 1
    pm.run_matrix(board, log, ("identity",), lambda line: None)
    board.fail[("unplant", "tmp")] = pm.UNPLANT_TRIES
    with pytest.raises(load("aba").ToolError) as e:
        pm.run_matrix(board, log, ("tmp", "daolab"), lambda line: None)
    assert "recover" in str(e.value)
    assert [c for c, _ in log.open_plants()] == ["tmp"] and len(board.there) == 1
    assert "daolab" not in [c[1] for c in board.calls if len(c) == 3]
    with pytest.raises(load("aba").ToolError) as e:             # open plants block new ones
        pm.run_matrix(board, log, ("daolab",), lambda line: None)
    assert "recover" in str(e.value)
    pm.recover(board, pm.PlantLog(log.path), lambda line: None)
    assert board.there == [] and log.open_plants() == []


def test_recover_fails_when_the_board_is_not_back_at_the_baseline(matrix):
    pm, log, board = matrix
    board.extra = ["tripwire:tmp:3"]
    with pytest.raises(load("aba").ToolError) as e:
        pm.recover(board, log, lambda line: None)
    assert "tripwire:tmp:3" in str(e.value)


def test_nothing_is_planted_on_a_board_that_is_not_at_the_baseline(matrix):
    pm, log, board = matrix
    board.extra = ["tripwire:proc:1"]
    for act in (pm.run_matrix, pm.hold):
        with pytest.raises(load("aba").ToolError):
            act(board, log, pm.REAL_CLASSES, lambda line: None)
    assert set(board.calls) == {("check",)} and log.open_plants() == []


def test_a_wrong_finding_fails_after_the_unplant(matrix):
    pm, log, board = matrix
    board.check = lambda: ["tripwire:bin:2"] if board.there else []
    with pytest.raises(load("aba").ToolError) as e:
        pm.run_matrix(board, log, ("bin",), lambda line: None)
    assert "tripwire:bin:2" in str(e.value) and board.there == []


def test_hold_leaves_the_plants_and_recover_removes_them(matrix):
    pm, log, board = matrix
    pm.hold(board, log, pm.REAL_CLASSES, lambda line: None)
    assert [c for c, _ in board.there] == list(pm.REAL_CLASSES)
    assert log.open_plants() == board.there
    pm.recover(board, pm.PlantLog(log.path), lambda line: None)
    assert board.there == [] and log.open_plants() == []


def test_a_hold_that_fails_part_way_unplants_everything(matrix):
    pm, log, board = matrix
    board.fail[("plant", "mount")] = 1
    with pytest.raises(load("aba").ToolError):
        pm.hold(board, log, pm.REAL_CLASSES, lambda line: None)
    assert board.there == [] and log.open_plants() == []


def test_a_torn_last_log_line_is_not_a_plant_and_does_not_hide_the_others(matrix):
    pm, log, board = matrix
    log.add("plant", "tmp", "daolab-plant-" + "1" * 16)
    with open(log.path, "a") as fh:
        fh.write('{"event": "unpl')
    again = pm.PlantLog(log.path)
    again.add("plant", "ssh", "daolab-plant-" + "2" * 16)
    assert [c for c, _ in pm.PlantLog(log.path).open_plants()] == ["tmp", "ssh"]


@pytest.mark.parametrize("cls", MOCK_ONLY)
def test_boot_and_kmod_are_refused_on_the_real_board(tmp_path, monkeypatch, capsys, cls):
    pm = load("plant_matrix")
    no_io(monkeypatch)
    for action in ("run", "hold"):
        assert pm.main([action, "--log", str(tmp_path / "l"), "--board-booked-for-testing",
                        "--class", cls]) == 2
        assert "mock only" in capsys.readouterr().out


@pytest.mark.parametrize("cls", MOCK_ONLY)
def test_the_board_side_code_refuses_them_too(cls):
    """Run with the root "/": it must refuse before it looks at anything."""
    ns = {"__name__": "agent"}
    exec(compile(load("plant_matrix").AGENT, "agent", "exec"), ns)

    def stop(*a, **k):
        raise AssertionError("it touched the file system")
    ns["os"] = types.SimpleNamespace(path=types.SimpleNamespace(join=stop), open=stop, lstat=stop)
    assert ns["run"](["plant", cls, "daolab-plant-" + "0" * 16, "/", "/proc"]) == "error:mock_only"


def test_the_mock_matrix_finds_every_class_with_the_real_checker(tmp_path, capsys):
    pm = load("plant_matrix")
    assert pm.main(["run", "--mock", "--mock-dir", str(tmp_path), "--log",
                    str(tmp_path / "log")]) == 0
    out = capsys.readouterr().out
    for cls in CLASSES:
        assert f"{cls}: found tripwire:{cls}:1, removed, tripwire:ok" in out
    assert pm.PlantLog(str(tmp_path / "log")).open_plants() == []
    assert "daolab-plant-" not in out                         # no names


def mock_board(pm, tmp_path):
    return pm.MockBoard(pm.make_mock_board(str(tmp_path / "board")))


@pytest.mark.parametrize("cls", CLASSES)
def test_unplant_removes_only_its_own_plant_and_can_be_repeated(tmp_path, cls):
    pm = load("plant_matrix")
    board = mock_board(pm, tmp_path)
    name = pm.new_name()
    assert board.agent("unplant", cls, name) == "absent"
    assert board.agent("plant", cls, name) == "planted"
    with pytest.raises(load("aba").ToolError):
        board.agent("plant", cls, name)                     # never over something that is there
    assert board.agent("unplant", cls, name) == "removed"
    assert board.agent("unplant", cls, name) == "absent"
    assert board.check() == []


def test_unplant_never_removes_a_changed_file_or_follows_a_link(tmp_path):
    pm = load("plant_matrix")
    board = mock_board(pm, tmp_path)
    name = pm.new_name()
    path = os.path.join(board.root, "etc", "ssh", name)
    private(tmp_path / "other", "someone else's")
    for make in (lambda: private(type(tmp_path)(path), "changed", 0o644),
                 lambda: os.symlink(tmp_path / "other", path)):
        make()
        with pytest.raises(load("aba").ToolError) as e:
            board.agent("unplant", "ssh", name)
        assert "not_ours" in str(e.value) and os.path.lexists(path)
        os.unlink(path)
    assert (tmp_path / "other").read_text() == "someone else's"


def test_the_real_board_is_reached_like_production_and_needs_its_baseline(tmp_path, monkeypatch):
    pm = load("plant_matrix")
    hosts = private(tmp_path / "kh", "x")
    calls = []

    class Transport:
        host, user, known_hosts = "10.0.0.9", "dao-test", hosts

        def run_root_text(self, script, args, stdin, timeout):
            calls.append((script, args, stdin))
            return 0, b"tripwire:ok\n"

    def run(argv, **kw):
        calls.append((argv, kw))
        return types.SimpleNamespace(returncode=0, stdout=b"planted\n")

    board = pm.RealBoard(Transport(), b"BASELINE", run=run)
    assert board.check() == []
    from service import runner
    assert calls[0] == (runner.DPU_TRIPWIRE_SCRIPT, ["--mode", "check"], b"BASELINE")
    name = pm.new_name()
    assert board.agent("plant", "tmp", name) == "planted"
    argv, kw = calls[1]
    assert argv[-12:] == ["10.0.0.9", "sudo", "-n", "/usr/bin/python3", "-I", "-B", "-", "plant",
                          "tmp", name, "/", "/proc"]
    assert "StrictHostKeyChecking=yes" in argv and "BatchMode=yes" in argv
    assert kw["input"] == pm.AGENT.encode() and kw["start_new_session"] is True
    # a synthetic baseline (or none) is not the board's baseline
    for baseline in (None, types.SimpleNamespace(kind="synthetic", data=b"")):
        monkeypatch.setattr(pm, "read_baseline", lambda d, h, b=baseline: b)
        with pytest.raises(load("aba").ToolError) as e:
            pm.real_board(types.SimpleNamespace(tripwire_dir="x", hw_class="sdp-pf1-vf8",
                                                inventory="x", dpu="dpu-01", known_hosts=hosts))
        assert "production baseline" in str(e.value)


# ---- readback ------------------------------------------------------------------------------------------

BDF = {"rpm_pf_b": "0002:04:00.0", "rpm_pf_a": "0002:03:00.0", "sdp_pf": "0002:01:00.0",
       "pem": "0001:00:10.0"}
HOST_VARS = {"bdf": BDF, "unsafe_roles": ["sdp_pf", "pem"], "unsafe_ids": ["177d:a065"],
             "unsafe_drivers": ["rvu_af"], "replay_roles": {"vpp": ["rpm_pf_b"]}}


def board_state(**change):
    """{role: {field: value}} changes on top of a good board state."""
    ids = {"rpm_pf_a": "177d:a063", "rpm_pf_b": "177d:a063", "sdp_pf": "177d:a065",
           "pem": "177d:a06c"}
    drivers = {"rpm_pf_a": "rvu_nicpf", "rpm_pf_b": "vfio-pci", "sdp_pf": "rvu_af", "pem": ""}
    devices = {BDF[r]: {"id": ids[r], "driver": drivers[r], "numvfs": 0, **change.get(r, {})}
               for r in BDF}
    return {"format": "daolab-readback/1", "devices": devices,
            "hugepages": change.get("hugepages", {"524288": 4, "2048": 0})}


def header():
    return {"public_id": PID, "profile": {
        "schema": "daolab-profile/1", "hw_class": "sdp-pf1-vf8", "usecase": "vpp",
        "devices": [{"role": "rpm_pf_a", "bdf": BDF["rpm_pf_a"], "id": "177d:a063",
                     "driver": "vfio-pci"},                    # not a vpp role: never replayed
                    {"role": "rpm_pf_b", "bdf": BDF["rpm_pf_b"], "id": "177d:a063",
                     "driver": "vfio-pci"}],
        "hugepages": {"524288": 4, "2048": 0}, "vf_counts": {"rpm_pf_a": 0}}}


def compare(before, after, hdr=None, host_vars=None):
    return load("readback").compare(hdr or header(), before, after, host_vars or HOST_VARS)


def test_readback_matches_the_profile():
    before = board_state(rpm_pf_b={"driver": "rvu_nicpf"})
    r = compare(before, board_state())
    assert r.problems == []
    assert (r.replayed, r.kept, r.unsafe, r.hugepages) == (1, 1, 2, 2)


@pytest.mark.parametrize("change,problem", [
    ({"rpm_pf_b": {"driver": "rvu_nicpf"}}, "driver:rpm_pf_b"),
    ({"rpm_pf_b": {"id": "177d:ffff"}}, "driver:rpm_pf_b"),
    ({"rpm_pf_a": {"driver": "vfio-pci"}}, "changed:rpm_pf_a"),
    ({"sdp_pf": {"driver": "vfio-pci"}}, "unsafe:sdp_pf"),
    ({"pem": {"driver": "vfio-pci"}}, "unsafe:pem"),
    ({"rpm_pf_b": {"numvfs": 2}}, "numvfs:1"),
    ({"hugepages": {"524288": 2, "2048": 0}}, "hugepages:524288"),
    ({"hugepages": {"524288": 4}}, "hugepages:2048")])
def test_readback_reports_each_mismatch_by_role_or_size(change, problem):
    assert problem in compare(board_state(), board_state(**change)).problems


def test_readback_without_any_unsafe_device_is_not_a_pass():
    before = board_state()
    for r in ("sdp_pf", "pem"):
        del before["devices"][BDF[r]]
    assert "unsafe:none_found" in compare(before, before).problems


def test_readback_needs_a_profile_and_checks_its_inputs():
    rb, aba = load("readback"), load("aba")
    for hdr in ({"profile": None}, {}, {"profile": {"schema": "x"}}):
        with pytest.raises(aba.ToolError):
            rb.compare(hdr, board_state(), board_state(), HOST_VARS)
    with pytest.raises(aba.ToolError):
        rb.compare(header(), {"format": "x"}, board_state(), HOST_VARS)


def test_readback_collect_only_reads_a_fake_sysfs(tmp_path):
    sysfs = tmp_path / "sys"
    dev = sysfs / "bus/pci/devices" / BDF["rpm_pf_b"]
    dev.mkdir(parents=True)
    (dev / "vendor").write_text("0x177d\n")
    (dev / "device").write_text("0xa063\n")
    (dev / "sriov_numvfs").write_text("3\n")
    (sysfs / "drivers/vfio-pci").mkdir(parents=True)
    os.symlink(sysfs / "drivers/vfio-pci", dev / "driver")
    pool = sysfs / "kernel/mm/hugepages/hugepages-524288kB"
    pool.mkdir(parents=True)
    (pool / "nr_hugepages").write_text("4\n")
    p = subprocess.run([sys.executable, "-I", os.path.join(ACC, "readback.py"), "collect",
                        "--sysfs", str(sysfs)], capture_output=True, timeout=60)
    assert p.returncode == 0 and p.stderr == b""
    assert json.loads(p.stdout) == {
        "format": "daolab-readback/1", "hugepages": {"524288": 4},
        "devices": {BDF["rpm_pf_b"]: {"id": "177d:a063", "driver": "vfio-pci", "numvfs": 3}}}


# ---- timing --------------------------------------------------------------------------------------------

def test_the_default_tree_is_the_largest_that_fits_the_raw_cap():
    t = load("timing")
    cap = 512 << 20

    def raw(files):                                   # tar: a header per entry, 10 KiB records
        size = 512 + files * (512 + (t.FILE_MIB << 20)) + 1024
        return -(-size // 10240) * 10240
    assert raw(t.FILES) <= cap < raw(t.FILES + 1)


@pytest.mark.parametrize("secs,other,ok", [((10, 200, 5, 5), 100, True),
                                           ((10, 400, 5, 5), 200, False),
                                           ((10, 580, 5, 5), 0, False)])
def test_the_comparison_uses_the_cleanup_window_and_the_job_timeout(capsys, secs, other, ok):
    t = load("timing")
    args = ["compare", "--cleanup-min", "10", "--job-timeout-sec", "1800",
            "--other-sec", str(other)]
    for name, s in zip(("capture", "fetch", "wipe", "verify"), secs):
        args += [f"--{name}-sec", str(s)]
    assert t.main(args) == (0 if ok else 1)
    out = capsys.readouterr().out
    assert f"total_sec={sum(secs) + other:.1f}" in out and f"fits={int(ok)}" in out
    assert t.main(args + ["--cleanup-min", "100", "--job-timeout-sec", "100"]) == 1


@pytest.mark.parametrize("bad", ["nan", "inf", "-1", "x"])
def test_a_time_must_be_a_real_number(bad, capsys):
    t = load("timing")
    with pytest.raises(SystemExit):
        t.main(["compare", "--capture-sec", bad, "--fetch-sec", "1", "--wipe-sec", "1",
                "--verify-sec", "1"])


def test_the_fetch_is_timed_the_way_production_fetches(tmp_path, monkeypatch, capsys):
    t = load("timing")
    seen = {}

    def run(argv, **kw):
        seen.update(argv=argv, **kw)
        dest = re.search(r"dest=(\S+)", argv[-1]).group(1)
        with open(dest, "wb") as fh:
            fh.write(b"x" * 2048)
        return types.SimpleNamespace(returncode=0)

    monkeypatch.setattr(t.subprocess, "run", run)
    assert t.main(["fetch", "--inventory", "inv.yml", "--dpu", "dpu-01", "--dest-dir",
                   str(tmp_path), "--ansible", "/v/bin/ansible"]) == 0
    argv = seen["argv"]
    assert argv[:7] == ["/v/bin/ansible", "-i", "inv.yml", "dpu-01", "-b", "-m",
                        "ansible.builtin.fetch"]
    assert f"src={t.SEALED} " in argv[-1] and argv[-1].endswith(" flat=true")
    assert seen["stdout"] == subprocess.DEVNULL and seen["stderr"] == subprocess.DEVNULL
    assert re.fullmatch(r"bytes=2048\nfetch_sec=\d+\.\d\n", capsys.readouterr().out)
    assert list(tmp_path.iterdir()) == []                     # the fetched copy is removed


@pytest.mark.requires_age
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="timing.py refuses to run as root")
def test_capture_wipe_and_verify_run_the_real_scripts_on_a_small_tree(tmp_path, capsys, age_path):
    t = load("timing")
    _, recipient = agecli.keygen()
    skel, tmp = tmp_path / "skel", tmp_path / "tmp"
    skel.mkdir()
    tmp.mkdir()
    common = ["--scripts", os.path.join(ROOT, "playbooks", "files"), "--tmp", str(tmp),
              "--skel", str(skel)]
    assert t.main(["capture", *common, "--recipient", recipient, "--files", "2", "--age",
                   age_path]) == 0
    out = capsys.readouterr().out
    assert re.fullmatch(r"(?:[a-z_]+=[0-9.]+\n)+", out), "numbers only"
    assert "data_bytes=2097152" in out and "capture_sec=" in out
    assert t.main(["capture", *common, "--recipient", recipient, "--age", age_path]) == 1
    capsys.readouterr()
    assert t.main(["finish", *common]) == 0
    out = capsys.readouterr().out
    assert re.fullmatch(r"wipe_sec=[0-9.]+\nverify_sec=[0-9.]+\n", out)
    assert list(tmp.iterdir()) == []


@pytest.fixture
def age_path():
    import shutil
    from service import config
    return shutil.which(config.settings.age_bin)


def test_finish_never_removes_a_dir_it_did_not_make(tmp_path, capsys):
    t = load("timing")
    other = tmp_path / "elsewhere"
    other.mkdir(mode=0o700)
    (other / "keep").write_text("x")
    os.symlink(other, tmp_path / t.WORK_NAME)
    args = ["finish", "--scripts", os.path.join(ROOT, "playbooks", "files"), "--tmp",
            str(tmp_path), "--skel", str(other)]
    assert t.main(args) == 1
    os.unlink(tmp_path / t.WORK_NAME)
    (tmp_path / t.WORK_NAME).mkdir(mode=0o755)
    os.chmod(tmp_path / t.WORK_NAME, 0o755)
    assert t.main(args) == 1
    assert (other / "keep").read_text() == "x" and (tmp_path / t.WORK_NAME).is_dir()


# ---- all of it --------------------------------------------------------------------------------------------

def test_the_board_side_code_parses_as_python_3_10_and_imports_only_the_stdlib():
    aba, pm = load("aba"), load("plant_matrix")
    sources = {"HOME_SCRIPT": aba.HOME_SCRIPT, "AGENT": pm.AGENT}
    for name in ("timing", "readback"):
        load(name)
        with open(os.path.join(ACC, f"{name}.py")) as fh:
            sources[name] = fh.read()
    for name, src in sources.items():
        tree = ast.parse(src, feature_version=(3, 10))
        top = [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))]
        mods = {a.name.split(".")[0] for n in top if isinstance(n, ast.Import) for a in n.names} \
            | {n.module.split(".")[0] for n in top if isinstance(n, ast.ImportFrom)}
        assert mods <= set(sys.stdlib_module_names), name


def test_the_signoff_has_every_ten_two_item_and_names_real_tools():
    assert os.path.isfile(SIGNOFF), "docs/acceptance/p9-signoff.md does not exist"
    with open(SIGNOFF) as fh:
        text = fh.read()
    for item in ("A->B->A", "512 MiB", "Board readback", "Plant matrix", "Human sign-off"):
        assert item in text
    for cls in CLASSES:
        assert f"`{cls}`" in text
    for person in ("Operator", "Second admin"):
        assert person in text
    tools = set(re.findall(r"scripts/acceptance/([a-z_]+\.(?:py|sh))", text))
    assert {"mock_suite.sh", "aba.py", "timing.py", "readback.py", "plant_matrix.py"} <= tools
    assert [x for x in sorted(tools) if not os.path.isfile(os.path.join(ACC, x))] == []
