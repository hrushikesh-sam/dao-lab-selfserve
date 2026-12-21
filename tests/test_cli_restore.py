"""B-108b: `daolab restore <reservation_id> <public_id>` on the user's machine.

GET key.age (B-108a) -> decrypt it with the local identity through agecli.decrypt_file (the
identity on age's stdin, key.age in a 0600 file in a 0700 temp dir, both removed after) -> S ->
POST /reservations/{id}/restore {public_id, s_b64} -> poll GET /jobs/{id} until it is done ->
print the status. S is never printed, logged, put in argv/env, or left in a file.

age is faked at subprocess.run (argv and env recorded, never stdin); the API at cli._api.
"""
import base64
import dataclasses
import logging
import os
import stat
import subprocess
import sys

import pytest

from service import agecli, cli, config

PID = "ab" * 16
SEALED = b"age-encryption.org/v1 sealed key.age"


def fake_identity(tag: str) -> str:
    return "AGE-SECRET-KEY-1" + (tag + "7" * 58)[:58]


CANARY = fake_identity("CANARYCLI108B")       # S, what key.age decrypts to
IDENTITY = fake_identity("USERIDENTITY")      # the user's local identity (not S)


def done(out=b"", rc=0):
    return subprocess.CompletedProcess([], rc, out, b"")


class Cli:
    def __init__(self, tmp_path, monkeypatch):
        self.tmp = tmp_path
        ident = tmp_path / "keys" / "identity.txt"
        ident.parent.mkdir(mode=0o700)
        ident.write_text(IDENTITY + "\n")
        os.chmod(ident, 0o600)
        self.settings = dataclasses.replace(config.settings, identity_file=str(ident),
                                            api_url="http://api.invalid", token="tok-alice")
        monkeypatch.setattr(config, "settings", self.settings)
        self.tempdir = tmp_path / "tmp"
        self.tempdir.mkdir()
        monkeypatch.setattr("tempfile.tempdir", str(self.tempdir))
        self.calls, self.api_calls, self.sleeps, self.seen = [], [], [], []
        self.decrypt_rc = 0
        self.job_states = ["pending", "running", "succeeded"]
        self.job_error = None
        self.api_fail = None

        def run(argv, **kw):
            args = list(argv)
            self.calls.append({"argv": args, "env": kw.get("env")})
            if "--version" in args:
                return done(b"v1.1.1\n")
            if args[:4] == [self.settings.age_bin, "-d", "-i", "-"]:
                path = args[4]
                st, dst = os.lstat(path), os.lstat(os.path.dirname(path))
                with open(path, "rb") as fh:
                    content = fh.read()
                self.seen.append({"path": path, "mode": stat.S_IMODE(st.st_mode),
                                  "dir_mode": stat.S_IMODE(dst.st_mode), "content": content,
                                  "identity_on_stdin": kw.get("input", b"").strip()
                                  == IDENTITY.encode()})
                if self.decrypt_rc:
                    return done(b"", self.decrypt_rc)
                return done((CANARY + "\n").encode())
            raise AssertionError(f"unexpected age call: {args[:1]}")

        def api(method, path, body=None, raw=False):
            self.api_calls.append((method, path, body))
            if self.api_fail == (method, path.split("/")[-1]):
                cli._die("forbidden: not your reservation")
            if method == "GET" and path == f"/snapshots/{PID}/key.age":
                assert raw is True
                return SEALED
            if method == "POST" and path == "/reservations/7/restore":
                return {"job_id": 42}
            if method == "GET" and path == "/jobs/42":
                state = self.job_states.pop(0) if len(self.job_states) > 1 else self.job_states[0]
                return {"id": 42, "kind": "restore", "state": state,
                        "error": self.job_error if state == "failed" else None}
            raise AssertionError(f"unexpected api call: {method} {path}")

        monkeypatch.setattr(agecli.subprocess, "run", run)
        monkeypatch.setattr(cli, "_api", api)
        monkeypatch.setattr("time.sleep", lambda sec: self.sleeps.append(sec))

    def main(self, monkeypatch, *argv):
        monkeypatch.setattr(sys, "argv", ["daolab", "restore", *argv])
        with pytest.raises(SystemExit) as exc:
            cli.main()
        return exc.value.code

    def posted(self):
        return [c for c in self.api_calls if c[0] == "POST"]

    def leaks(self, text: str) -> bool:
        b = base64.b64encode(CANARY.encode()).decode()
        return any(x in text for x in (CANARY, CANARY[16:30], b, b[8:28]))


@pytest.fixture
def rc(tmp_path, monkeypatch):
    return Cli(tmp_path, monkeypatch)


def files_with_canary(top):
    found = []
    for dirpath, _dirs, names in os.walk(top):
        for n in names:
            p = os.path.join(dirpath, n)
            with open(p, "rb") as fh:
                data = fh.read()
            if CANARY.encode() in data or CANARY[16:30].encode() in data:
                found.append(p)
    return found


def test_restore_decrypts_key_age_posts_s_and_waits_for_the_job(rc, monkeypatch, capsys):
    assert rc.main(monkeypatch, "7", PID) == 0
    out = capsys.readouterr()
    assert "restore job 42: succeeded" in out.out
    posts = rc.posted()
    assert len(posts) == 1
    _m, path, body = posts[0]
    assert path == "/reservations/7/restore" and list(body) == ["public_id", "s_b64"]
    assert body["public_id"] == PID
    assert base64.b64decode(body["s_b64"]) == CANARY.encode()     # S, without its newline
    assert [c[1] for c in rc.api_calls].count("/jobs/42") == 3     # polled until done
    assert rc.sleeps and all(s > 0 for s in rc.sleeps)


def test_key_age_goes_to_age_as_a_0600_file_in_a_0700_dir_and_is_removed(rc, monkeypatch):
    assert rc.main(monkeypatch, "7", PID) == 0
    [seen] = rc.seen
    assert seen["content"] == SEALED
    assert seen["mode"] == 0o600 and seen["dir_mode"] == 0o700
    assert seen["identity_on_stdin"] is True
    assert seen["path"].startswith(str(rc.tempdir))
    assert not os.path.exists(seen["path"])
    assert os.listdir(rc.tempdir) == []                             # nothing left behind


def test_a_failed_job_exits_1_and_prints_its_error(rc, monkeypatch, capsys):
    rc.job_states, rc.job_error = ["running", "failed"], "snapshot_key_mismatch"
    assert rc.main(monkeypatch, "7", PID) == 1
    out = capsys.readouterr().out
    assert "restore job 42: failed" in out and "snapshot_key_mismatch" in out


def test_a_decrypt_failure_posts_nothing_and_removes_the_temp_file(rc, monkeypatch, capsys):
    rc.decrypt_rc = 1
    assert rc.main(monkeypatch, "7", PID) == 1
    assert agecli.DECRYPT_FAILED in capsys.readouterr().err
    assert rc.posted() == []
    assert os.listdir(rc.tempdir) == []


def test_a_missing_identity_file_posts_nothing(rc, monkeypatch, capsys):
    os.unlink(rc.settings.identity_file)
    assert rc.main(monkeypatch, "7", PID) == 1
    assert "identity" in capsys.readouterr().err
    assert rc.posted() == [] and rc.seen == []


def test_a_refused_key_age_download_posts_nothing(rc, monkeypatch):
    rc.api_fail = ("GET", "key.age")
    assert rc.main(monkeypatch, "7", PID) == 1
    assert rc.posted() == [] and rc.seen == []


def test_a_refused_restore_post_does_not_poll(rc, monkeypatch, capsys):
    rc.api_fail = ("POST", "restore")
    assert rc.main(monkeypatch, "7", PID) == 1
    assert not any(c[1].startswith("/jobs/") for c in rc.api_calls)
    assert os.listdir(rc.tempdir) == []


def test_a_job_that_never_finishes_gives_up(rc, monkeypatch, capsys):
    rc.job_states = ["running"]
    monkeypatch.setattr(cli, "RESTORE_WAIT_SEC", 10, raising=False)
    monkeypatch.setattr(cli, "RESTORE_POLL_SEC", 2, raising=False)
    assert rc.main(monkeypatch, "7", PID) == 1
    assert "still running" in capsys.readouterr().err


@pytest.mark.parametrize("bad", [["x", PID], ["7"], ["7", PID, "extra"]])
def test_bad_arguments_are_refused_by_argparse(rc, monkeypatch, bad):
    assert rc.main(monkeypatch, *bad) == 2
    assert rc.api_calls == [] and rc.calls == []


@pytest.mark.parametrize("case", ["ok", "failed_job", "decrypt_fail", "post_refused"])
def test_canary_s_is_never_printed_logged_in_argv_env_or_left_in_a_file(rc, monkeypatch, capsys,
                                                                        caplog, case):
    caplog.set_level(logging.DEBUG)
    if case == "failed_job":
        rc.job_states, rc.job_error = ["failed"], "restore:age_error"
    if case == "decrypt_fail":
        rc.decrypt_rc = 1
    if case == "post_refused":
        rc.api_fail = ("POST", "restore")
    rc.main(monkeypatch, "7", PID)
    out = capsys.readouterr()
    assert not rc.leaks(out.out) and not rc.leaks(out.err)
    assert not rc.leaks(caplog.text)
    assert not rc.leaks(repr([(c["argv"], c["env"]) for c in rc.calls]))
    assert not rc.leaks(repr([c for c in rc.api_calls if c[0] != "POST"]))
    assert files_with_canary(rc.tmp) == []
    assert os.listdir(rc.tempdir) == []


# ---- AUD-12: `daolab snapshot download <public_id> <dir>` ------------------------------------

DL_FILES = {"key.age": b"age-encryption.org/v1 key", "hdr.json": b"{}", "payload": b"sealed-payload"}
DL_NAMES = {"key.age": f"{PID}.key.age", "hdr.json": f"{PID}.hdr.json", "payload": f"{PID}.age"}


def download(monkeypatch, *argv):
    calls = []

    def api(method, path, body=None, raw=False):
        calls.append((method, path))
        assert method == "GET" and raw is True
        return DL_FILES[path.rsplit("/", 1)[1]]

    monkeypatch.setattr(config, "settings", dataclasses.replace(
        config.settings, api_url="http://api.invalid", token="tok-alice"))
    monkeypatch.setattr(cli, "_api", api)
    monkeypatch.setattr(sys, "argv", ["daolab", "snapshot", "download", *argv])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    return exc.value.code, calls


@pytest.mark.parametrize("bad", ["../" + PID, PID.upper(), PID[:-1], PID + "0", "x" * 32, ""])
def test_snapshot_download_validates_id_and_writes_0600(tmp_path, monkeypatch, capsys, bad):
    # a bad id: refused before any request, nothing created
    out = tmp_path / "bad"
    code, calls = download(monkeypatch, bad, str(out))
    assert code != 0 and calls == [] and not out.exists()
    assert "public_id" in capsys.readouterr().err

    # a good id into a new directory: dir 0700, each file 0600 with the served bytes
    out = tmp_path / "new" / "snaps"
    code, calls = download(monkeypatch, PID, str(out))
    assert code == 0 and len(calls) == 3
    assert stat.S_IMODE(os.lstat(out).st_mode) == 0o700
    for suffix, name in DL_NAMES.items():
        st = os.lstat(out / name)
        assert stat.S_ISREG(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o600
        assert (out / name).read_bytes() == DL_FILES[suffix]

    # again into the same directory: an existing file is an error and is left as it was
    (out / DL_NAMES["hdr.json"]).write_bytes(b"mine")
    code, _ = download(monkeypatch, PID, str(out))
    assert code != 0 and "exists" in capsys.readouterr().err
    assert (out / DL_NAMES["hdr.json"]).read_bytes() == b"mine"


def test_snapshot_download_refuses_symlinks_and_loose_directories(tmp_path, monkeypatch, capsys):
    victim = tmp_path / "victim"
    victim.write_bytes(b"do not touch")
    # a symlink in place of one of the files
    out = tmp_path / "out"
    out.mkdir(mode=0o700)
    os.symlink(victim, out / DL_NAMES["key.age"])
    code, calls = download(monkeypatch, PID, str(out))
    assert code != 0 and calls == []
    assert victim.read_bytes() == b"do not touch"
    assert sorted(os.listdir(out)) == [DL_NAMES["key.age"]]
    # the directory itself a symlink
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    os.symlink(real, tmp_path / "link")
    code, calls = download(monkeypatch, PID, str(tmp_path / "link"))
    assert code != 0 and calls == [] and os.listdir(real) == []
    # a group- or world-writable directory
    for mode in (0o770, 0o707):
        loose = tmp_path / f"loose{mode:o}"
        loose.mkdir()
        os.chmod(loose, mode)
        code, calls = download(monkeypatch, PID, str(loose))
        assert code != 0 and calls == [] and os.listdir(loose) == []
    capsys.readouterr()
