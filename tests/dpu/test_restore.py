"""B-110: playbooks/files/daolab-restore.py, the DPU-side restore of /home/lab.

The script runs as root on the DPU (Python 3.10, errata E-3/E-6). It reads S (the snapshot's age
identity) from stdin, checks the home is equal to skel (Q-RESTORE), then decrypts the staged
ciphertext twice with `age -d -i -` (S on age's stdin only, E-5): pass 1 inspects every tar member
(Q-MEMBERS) and writes nothing; pass 2 extracts with GNU tar (--numeric-owner --same-owner
--same-permissions --no-overwrite-dir) and clears setuid/setgid. It deletes the ciphertext in
every case and prints one JSON line {"status", "reason", "files"}: never a name or a path.

These tests run the script with the running interpreter (3.12/3.13 in the main suite, 3.10 in the
`dpu-scripts` CI job), with real tar and, where marked requires_age, the real age v1.1.1. They run
as an ordinary user, so they pass the test-only `--test-nonroot` flag (the engine never does:
tests/test_engine_restore.py). Ownership is checked through a tarfile listing of the decrypted
stream instead of chown. Test identities are generated in tmp_path; the S line is read from that
file into memory and only ever goes to the script's stdin.
"""
import gzip
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SCRIPT = os.path.join(REPO, "playbooks", "files", "daolab-restore.py")
CAPTURE = os.path.join(REPO, "playbooks", "files", "daolab-capture.py")

PID = "0123456789abcdef0123456789abcdef"
PLANT = "PLANTED-b110-rx4"            # in every planted name; must never reach stdout/stderr
KEYS = ["status", "reason", "files"]
STATUSES = {"restored", "refused", "partial"}
REASONS = {"ok", "bad_args", "not_root", "bad_compression", "path_unsafe", "ciphertext_unsafe",
           "mount_under_home", "home_missing", "home_not_dir", "home_owner", "home_not_empty",
           "bad_identity", "age_failed", "gzip_failed", "tar_format", "name_unsafe",
           "type_unsafe", "symlink_escape", "through_symlink", "hardlink_unsafe",
           "duplicate_member", "cap_exceeded", "tar_failed", "stream_changed", "clear_failed",
           "interrupted"}
# An S-shaped canary (rule 8), built at run time so the full key shape is not in the source.
S_CANARY = "AGE-SECRET-KEY-1" + "Q" * 58

BASE_MOUNTS = ("22 1 8:2 / / rw,relatime shared:1 - ext4 /dev/sda2 rw\n"
               "23 22 0:5 / /proc rw shared:2 - proc proc rw\n"
               "25 22 0:6 / /run rw,nosuid master:3 propagate_from:1 - tmpfs tmpfs rw\n")

requires_age = pytest.mark.requires_age


def _tool(var, default):
    return shutil.which(os.environ.get(var) or default)


AGE = _tool("DAOLAB_AGE_BIN", "age")
AGE_KEYGEN = _tool("DAOLAB_AGE_KEYGEN_BIN", "age-keygen")


class Identity:
    """A fresh age identity in a 0600 file under tmp_path. `s` is its secret line (bytes, in
    memory only); `recipient` its public half."""

    def __init__(self, tmp_path, name="id"):
        self.path = tmp_path / f"{name}.txt"
        subprocess.run([AGE_KEYGEN, "-o", str(self.path)], check=True, capture_output=True,
                       stdin=subprocess.DEVNULL)
        os.chmod(self.path, 0o600)
        self.s = next(l for l in self.path.read_bytes().splitlines()
                      if l.startswith(b"AGE-SECRET-KEY-1"))
        self.recipient = subprocess.run([AGE_KEYGEN, "-y", str(self.path)], check=True,
                                        capture_output=True).stdout.decode().strip()


class Result:
    def __init__(self, rc, stdout, stderr):
        self.rc, self.stdout, self.stderr = rc, stdout, stderr
        self.doc = None


class Board:
    """A temp DPU: <root>/home/lab, <root>/etc/skel, the root-only restore dir with the staged
    ciphertext, a fake mountinfo, and an `outside` dir that must never change."""

    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.root = tmp_path / "dpu"
        self.home = self.root / "home" / "lab"
        self.skel = self.root / "etc" / "skel"
        self.restdir = self.root / "var" / "lib" / "daolab" / "restore"
        self.ct = self.restdir / f"{PID}.age"
        self.mountinfo = tmp_path / "mountinfo"
        self.outside = self.root / "outside"
        self.skel.mkdir(parents=True)
        (self.skel / ".bashrc").write_text("# skel bashrc\n")
        (self.skel / ".profile").write_text("# skel profile\n")
        self.home.mkdir(parents=True)
        self.reset_home()
        self.restdir.mkdir(parents=True)
        os.chmod(self.restdir, 0o700)
        self.outside.mkdir()
        (self.outside / "keep.txt").write_text("outside data\n")
        self.mountinfo.write_text(BASE_MOUNTS)

    def reset_home(self):
        for name in os.listdir(self.home):
            p = self.home / name
            if p.is_dir() and not p.is_symlink():
                for dirpath, dirnames, _ in os.walk(p):
                    for d in dirnames:
                        os.chmod(os.path.join(dirpath, d), 0o700)
                shutil.rmtree(p)
            else:
                p.unlink()
        for p in self.skel.iterdir():
            shutil.copy2(p, self.home / p.name)

    def seal(self, recipient, payload: bytes):
        """`payload` (already gzip) as the staged ciphertext, root-only style (0600)."""
        if self.ct.exists():
            self.ct.unlink()
        subprocess.run([AGE, "-r", recipient, "-o", str(self.ct)], input=payload, check=True,
                       capture_output=True)
        os.chmod(self.ct, 0o600)

    def args(self, **over):
        vals = {"home": str(self.home), "skel": str(self.skel),
                "owner-uid": str(os.geteuid()), "ciphertext": str(self.ct),
                "compression": "gzip", "cap-bytes": "536870912", "age": str(AGE or "/no/age"),
                "mountinfo": str(self.mountinfo)}
        vals.update({k.replace("_", "-"): v for k, v in over.items()})
        argv = []
        for k, v in vals.items():
            if v is not None:
                argv += [f"--{k}", v]
        return argv

    def run(self, stdin: bytes, argv=None, nonroot=True, timeout=120, **over):
        assert os.path.isfile(SCRIPT), "playbooks/files/daolab-restore.py is not written yet"
        argv = self.args(**over) if argv is None else argv
        if nonroot:
            argv = argv + ["--test-nonroot"]
        p = subprocess.run([sys.executable, "-I", SCRIPT] + argv, input=stdin,
                           capture_output=True, timeout=timeout)
        res = Result(p.returncode, p.stdout, p.stderr)
        res.doc = check_safe(res, self)
        return res

    def tree(self):
        return tree(self.home)


def check_safe(res, board):
    """The output contract, for every outcome: one JSON line, fixed keys and codes, exit 0 only
    for restored, nothing on stderr, no planted name, temp path or S anywhere, and the staged
    ciphertext is gone."""
    for stream in (res.stdout, res.stderr):
        assert PLANT.encode() not in stream
        assert str(board.tmp).encode() not in stream
        assert S_CANARY.encode() not in stream
        assert b"AGE-SECRET-KEY-1" not in stream
    assert res.stderr == b""
    assert res.stdout.endswith(b"\n") and res.stdout.count(b"\n") == 1, res.stdout
    doc = json.loads(res.stdout)
    assert list(doc) == KEYS, doc
    assert doc["status"] in STATUSES and doc["reason"] in REASONS, doc
    assert isinstance(doc["files"], int) and doc["files"] >= 0
    assert (res.rc == 0) == (doc["status"] == "restored"), (res.rc, doc)
    assert not board.ct.exists(), "the staged ciphertext must be gone in every case"
    assert sorted(os.listdir(board.outside)) == ["keep.txt"]
    return doc


def tree(path):
    """{relpath: (type, mode, content-or-target)} without following links."""
    out = {}
    for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
        for name in dirnames + filenames:
            p = os.path.join(dirpath, name)
            st = os.lstat(p)
            rel = os.path.relpath(p, path)
            if stat.S_ISLNK(st.st_mode):
                out[rel] = ("l", None, os.readlink(p))
            elif stat.S_ISDIR(st.st_mode):
                out[rel] = ("d", stat.S_IMODE(st.st_mode), None)
            else:
                with open(p, "rb") as fh:
                    out[rel] = ("f", stat.S_IMODE(st.st_mode), fh.read())
    return out


# ---- archive builders ---------------------------------------------------------------------------

def _info(name, type_=tarfile.REGTYPE, size=0, mode=0o644, linkname="", uid=None):
    i = tarfile.TarInfo(name)
    i.type, i.size, i.mode, i.linkname = type_, size, mode, linkname
    i.uid = os.geteuid() if uid is None else uid
    i.gid = os.getegid()
    i.mtime = 1700000000
    return i


def archive(members, fmt=tarfile.PAX_FORMAT):
    """gzip(tar) of `members`: (name, kind, data/target, extra dict). kind: f d l h c b p."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=fmt) as t:
        t.addfile(_info(".", tarfile.DIRTYPE, mode=0o750))
        for m in members:
            name, kind = m[0], m[1]
            arg = m[2] if len(m) > 2 else None
            extra = m[3] if len(m) > 3 else {}
            if kind == "f":
                data = arg if isinstance(arg, bytes) else b"data\n"
                t.addfile(_info(name, size=len(data), **extra), io.BytesIO(data))
            elif kind == "d":
                t.addfile(_info(name, tarfile.DIRTYPE, **{"mode": 0o755, **extra}))
            elif kind == "l":
                t.addfile(_info(name, tarfile.SYMTYPE, mode=0o777, linkname=arg, **extra))
            elif kind == "h":
                t.addfile(_info(name, tarfile.LNKTYPE, linkname=arg, **extra))
            elif kind == "c":
                i = _info(name, tarfile.CHRTYPE, **extra)
                i.devmajor, i.devminor = 1, 3
                t.addfile(i)
            elif kind == "p":
                t.addfile(_info(name, tarfile.FIFOTYPE, **extra))
    return gzip.compress(buf.getvalue(), compresslevel=1, mtime=0)


def pax_file(name, data, pax_headers):
    """gzip(tar) with one regular file carrying extra pax headers (e.g. SCHILY.xattr.*)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as t:
        t.addfile(_info(".", tarfile.DIRTYPE, mode=0o750))
        i = _info(name, size=len(data))
        i.pax_headers = dict(pax_headers)
        t.addfile(i, io.BytesIO(data))
    return gzip.compress(buf.getvalue(), compresslevel=1, mtime=0)


@pytest.fixture
def board(tmp_path):
    return Board(tmp_path)


@pytest.fixture
def ident(tmp_path):
    return Identity(tmp_path)


# ---- arguments and refusals before age (no age needed) ------------------------------------------

def test_refuses_to_read_s_unless_root(board):
    board.ct.write_bytes(b"sealed")
    os.chmod(board.ct, 0o600)
    r = board.run(S_CANARY.encode() + b"\n", nonroot=False)
    if os.geteuid() == 0:
        pytest.skip("running as root")
    assert r.doc == {"status": "refused", "reason": "not_root", "files": 0}
    assert r.rc == 1


@pytest.mark.parametrize("over", [
    {"compression": "zstd"}, {"compression": "none"}, {"compression": "GZIP"}])
def test_any_compression_other_than_gzip_is_refused(board, over):
    board.ct.write_bytes(b"sealed")
    os.chmod(board.ct, 0o600)
    r = board.run(S_CANARY.encode() + b"\n", **over)
    assert r.doc["status"] == "refused"
    assert r.doc["reason"] in ("bad_compression", "bad_args")
    if over["compression"] in ("zstd", "none"):
        assert r.doc["reason"] == "bad_compression"
    assert board.tree() == tree(board.skel)


@pytest.mark.parametrize("argv_mut", [
    lambda a: a + ["--home", "/tmp/x"],                 # repeated option
    lambda a: [x for x in a if x != "--age"][:-1],      # missing option
    lambda a: a + ["--bogus", "1"],
])
def test_bad_arguments_are_refused(board, argv_mut):
    r = board.run(b"", argv=argv_mut(board.args()))
    assert r.doc == {"status": "refused", "reason": "bad_args", "files": 0}


def test_unsafe_paths_are_refused(board):
    board.ct.write_bytes(b"sealed")
    os.chmod(board.ct, 0o600)
    r = board.run(S_CANARY.encode() + b"\n", home="/home")
    assert r.doc["reason"] == "path_unsafe"


def test_a_ciphertext_with_the_wrong_name_or_mode_is_refused(board):
    os.chmod(board.ct.parent, 0o755)
    board.ct.write_bytes(b"sealed")
    os.chmod(board.ct, 0o600)
    r = board.run(S_CANARY.encode() + b"\n")
    assert r.doc["reason"] == "ciphertext_unsafe"


def test_a_mount_under_the_home_is_refused(board):
    board.ct.write_bytes(b"sealed")
    os.chmod(board.ct, 0o600)
    with open(board.mountinfo, "a") as fh:
        fh.write(f"90 22 8:2 / {board.home}/sub rw - ext4 /dev/sda2 rw\n")
    r = board.run(S_CANARY.encode() + b"\n")
    assert r.doc["reason"] == "mount_under_home"


def test_a_home_with_more_than_skel_is_refused_and_untouched(board):
    board.ct.write_bytes(b"sealed")
    os.chmod(board.ct, 0o600)
    (board.home / f"work-{PLANT}.txt").write_text("mine\n")
    before = board.tree()
    r = board.run(S_CANARY.encode() + b"\n")
    assert r.doc["reason"] == "home_not_empty"
    assert board.tree() == before


def test_a_missing_home_is_refused(board):
    board.ct.write_bytes(b"sealed")
    os.chmod(board.ct, 0o600)
    shutil.rmtree(board.home)
    assert board.run(S_CANARY.encode() + b"\n").doc["reason"] == "home_missing"


def test_a_home_owned_by_someone_else_is_refused(board):
    board.ct.write_bytes(b"sealed")
    os.chmod(board.ct, 0o600)
    r = board.run(S_CANARY.encode() + b"\n", owner_uid=str(os.geteuid() + 1))
    assert r.doc["reason"] == "home_owner"


@pytest.mark.parametrize("stdin", [b"", b"not a key\n", S_CANARY.lower().encode() + b"\n",
                                   (S_CANARY + "\n" + S_CANARY + "\n").encode(),
                                   b"X" * 100000])
def test_stdin_must_be_exactly_one_identity_line(board, stdin):
    board.ct.write_bytes(b"sealed")
    os.chmod(board.ct, 0o600)
    r = board.run(stdin)
    assert r.doc == {"status": "refused", "reason": "bad_identity", "files": 0}
    assert board.tree() == tree(board.skel)


# ---- with the real age ----------------------------------------------------------------------------

def _decrypted_listing(ident, ct):
    """(name, uid, gid, mode) of every member of a sealed snapshot, decrypted in the test."""
    plain = subprocess.run([AGE, "-d", "-i", str(ident.path), str(ct)], check=True,
                           capture_output=True).stdout
    with tarfile.open(fileobj=io.BytesIO(gzip.decompress(plain)), mode="r:") as t:
        return [(m.name, m.uid, m.gid, m.mode) for m in t.getmembers()]


@requires_age
def test_round_trip_from_the_b109a_capture(board, ident, tmp_path):
    """capture (B-109a) -> wipe back to skel -> restore: the same tree, setuid cleared; the
    numeric owners are the ones in the archive (checked through a listing, as non-root)."""
    h = board.home
    (h / f"notes-{PLANT}.txt").write_text("my work\n")
    (h / "proj" / "src").mkdir(parents=True)
    (h / "proj" / "src" / "main.c").write_text("int main(){}\n")
    os.symlink("proj/src", h / "srclink")
    os.link(h / "proj" / "src" / "main.c", h / "proj" / "hard.c")
    (h / "tool").write_bytes(b"#!/bin/sh\n")
    os.chmod(h / "tool", 0o4755)
    (h / ".bashrc").write_text("# changed\n")
    sysroot = tmp_path / "sys"
    (sysroot / "fs").mkdir(parents=True)
    for n in ("protected_hardlinks", "protected_symlinks"):
        (sysroot / "fs" / n).write_text("1\n")
    expect = board.tree()
    cap = subprocess.run([sys.executable, "-I", CAPTURE, "--home", str(h), "--skel",
                          str(board.skel), "--recipient", ident.recipient, "--out", str(board.ct),
                          "--cap-bytes", "536870912", "--age", AGE, "--owner-uid",
                          str(os.geteuid()), "--mountinfo", str(board.mountinfo),
                          "--sysctl-root", str(sysroot)], capture_output=True, timeout=120)
    assert json.loads(cap.stdout)["status"] == "saved", cap.stdout
    listing = _decrypted_listing(ident, board.ct)
    assert {(uid, gid) for _n, uid, gid, _m in listing} == {(os.geteuid(), os.getegid())}
    board.reset_home()
    r = board.run(ident.s + b"\n")
    assert r.doc == {"status": "restored", "reason": "ok", "files": len(listing) - 1}
    got = board.tree()
    expect["tool"] = ("f", 0o755, expect["tool"][2])           # setuid cleared (Q-MEMBERS)
    assert got == expect
    st = os.lstat(h / "proj" / "hard.c")
    assert st.st_nlink == 2 and st.st_ino == os.lstat(h / "proj" / "src" / "main.c").st_ino


@requires_age
def test_root_owned_members_keep_their_numeric_owner_in_the_archive(board, ident):
    """E-6: restore preserves ownership. As non-root tar can't chown to 0, so the listing is
    what proves the uid travels, and the run itself is a partial (tar rc 2)."""
    payload = archive([("./mine.txt", "f", b"a\n"), ("./root-out.txt", "f", b"b\n", {"uid": 0})])
    with tarfile.open(fileobj=io.BytesIO(gzip.decompress(payload)), mode="r:") as t:
        assert {m.name: m.uid for m in t.getmembers()}["./root-out.txt"] == 0
    board.seal(ident.recipient, payload)
    r = board.run(ident.s + b"\n")
    if os.geteuid() == 0:
        assert r.doc["status"] == "restored"
        assert os.lstat(board.home / "root-out.txt").st_uid == 0
    else:
        assert r.doc == {"status": "partial", "reason": "tar_failed", "files": 2}


@requires_age
def test_setuid_and_setgid_are_cleared_on_restore(board, ident):
    payload = archive([("./suid", "f", b"x\n", {"mode": 0o4755}),
                       ("./sgid", "f", b"y\n", {"mode": 0o2755}),
                       ("./sgdir", "d", None, {"mode": 0o2775})])
    board.seal(ident.recipient, payload)
    r = board.run(ident.s + b"\n")
    assert r.doc == {"status": "restored", "reason": "ok", "files": 3}
    for name in ("suid", "sgid", "sgdir"):
        assert stat.S_IMODE(os.lstat(board.home / name).st_mode) & 0o6000 == 0, name


@requires_age
def test_a_partial_extraction_still_clears_setuid(board, ident):
    if os.geteuid() == 0:
        pytest.skip("root can chown, so the uid-0 member does not fail tar")
    payload = archive([("./suid", "f", b"x\n", {"mode": 0o4755}),
                       ("./root-out.txt", "f", b"b\n", {"uid": 0})])
    board.seal(ident.recipient, payload)
    r = board.run(ident.s + b"\n")
    assert r.doc["status"] == "partial"
    assert stat.S_IMODE(os.lstat(board.home / "suid").st_mode) & 0o6000 == 0


HOSTILE = {
    "absolute path": ([("/abs-" + PLANT, "f")], "name_unsafe"),
    "dot-dot": ([("../" + PLANT, "f")], "name_unsafe"),
    "dot-dot inside": ([("./a/../../" + PLANT, "f")], "name_unsafe"),
    "control char": ([("./a\n" + PLANT, "f")], "name_unsafe"),
    "symlink escape": ([("./lnk-" + PLANT, "l", "../../outside")], "symlink_escape"),
    "absolute symlink": ([("./lnk-" + PLANT, "l", "/etc")], "symlink_escape"),
    "member through a symlink": ([("./sub", "d"), ("./d-" + PLANT, "l", "sub"),
                                  ("./d-" + PLANT + "/x", "f")], "through_symlink"),
    "member through a later symlink": ([("./d-" + PLANT + "/x", "f"),
                                        ("./d-" + PLANT, "l", "sub")], "through_symlink"),
    "symlink target through a symlink": ([("./p", "d"), ("./q", "d"), ("./p/x", "l", "../q"),
                                          ("./a-" + PLANT, "l", "p/x/../..")], "symlink_escape"),
    "hardlink outside": ([("./h-" + PLANT, "h", "../../outside/keep.txt")], "hardlink_unsafe"),
    "hardlink to a non-member": ([("./h-" + PLANT, "h", "./nope")], "hardlink_unsafe"),
    "hardlink to a symlink": ([("./l", "l", "x"), ("./h-" + PLANT, "h", "./l")],
                              "hardlink_unsafe"),
    "device node": ([("./dev-" + PLANT, "c")], "type_unsafe"),
    "fifo": ([("./fifo-" + PLANT, "p")], "type_unsafe"),
    "duplicate": ([("./dup-" + PLANT, "f"), ("./dup-" + PLANT, "f")], "duplicate_member"),
}


@requires_age
@pytest.mark.parametrize("case", sorted(HOSTILE))
def test_hostile_archives_are_refused_and_nothing_is_written(board, ident, case):
    members, reason = HOSTILE[case]
    payload = archive([("./first-ok.txt", "f", b"would be written\n")] + members)
    board.seal(ident.recipient, payload)
    r = board.run(ident.s + b"\n")
    assert r.doc == {"status": "refused", "reason": reason, "files": 0}, case
    assert board.tree() == tree(board.skel), "pass 1 must write nothing"


@requires_age
def test_over_the_cap_is_refused_and_nothing_is_written(board, ident):
    payload = archive([("./big-" + PLANT, "f", os.urandom(64 << 10))])
    board.seal(ident.recipient, payload)
    r = board.run(ident.s + b"\n", cap_bytes="16384")
    assert r.doc == {"status": "refused", "reason": "cap_exceeded", "files": 0}
    assert board.tree() == tree(board.skel)


@requires_age
def test_a_wrong_s_is_refused_by_age_and_nothing_is_written(board, ident, tmp_path):
    other = Identity(tmp_path, "other")
    board.seal(ident.recipient, archive([("./x-" + PLANT, "f")]))
    r = board.run(other.s + b"\n")
    assert r.doc == {"status": "refused", "reason": "age_failed", "files": 0}
    assert board.tree() == tree(board.skel)


@requires_age
def test_the_canary_s_is_refused_by_age(board, ident):
    board.seal(ident.recipient, archive([("./x-" + PLANT, "f")]))
    r = board.run(S_CANARY.encode() + b"\n")
    assert r.doc == {"status": "refused", "reason": "age_failed", "files": 0}


@requires_age
def test_a_payload_that_is_not_gzip_is_refused(board, ident):
    board.seal(ident.recipient, b"plain tar would be here")
    r = board.run(ident.s + b"\n")
    assert r.doc["status"] == "refused" and r.doc["reason"] in ("gzip_failed", "tar_format")


@requires_age
def test_trailing_garbage_after_the_gzip_stream_is_refused(board, ident):
    board.seal(ident.recipient, archive([("./x", "f")]) + b"garbage")
    r = board.run(ident.s + b"\n")
    assert r.doc == {"status": "refused", "reason": "gzip_failed", "files": 0}


@requires_age
def test_xattrs_in_the_archive_are_not_restored(board, ident):
    """Q-6: no --xattrs/--acls on extract. A security.capability (file capabilities, as strong
    as setuid) or a user xattr in the archive's pax headers is ignored. Setting
    security.capability for real needs CAP_SETFCAP, which an ordinary test user lacks, so the
    archive is built with tarfile; what is asserted is that GNU tar does not apply it and still
    exits 0."""
    payload = pax_file("./cap-" + PLANT, b"bin\n", {
        "SCHILY.xattr.security.capability": "\x01\x00\x00\x02\x00\x20\x00\x00" + "\x00" * 12,
        "SCHILY.xattr.user.daolab": "planted"})
    board.seal(ident.recipient, payload)
    r = board.run(ident.s + b"\n")
    assert r.doc == {"status": "restored", "reason": "ok", "files": 1}
    names = os.listxattr(board.home / ("cap-" + PLANT), follow_symlinks=False)
    assert "security.capability" not in names and "user.daolab" not in names


@requires_age
def test_a_restored_home_keeps_its_own_metadata(board, ident):
    """--no-overwrite-dir: the archive's `.` entry (mode 0750 here) does not change the home."""
    os.chmod(board.home, 0o711)
    board.seal(ident.recipient, archive([("./x", "f")]))
    assert board.run(ident.s + b"\n").doc["status"] == "restored"
    assert stat.S_IMODE(os.lstat(board.home).st_mode) == 0o711
