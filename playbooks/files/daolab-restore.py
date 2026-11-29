#!/usr/bin/python3
"""daolab-restore.py - restore one sealed snapshot into /home/lab on the DPU (B-110).

Runs as root on the DPU during the owner's active slot (design v1.1 section 6 "Restore", step 3;
errata E-5, E-6), with Python 3.10 standard library only (E-3). The controller streams S (the
snapshot's age identity) over SSH stdin:

    ssh ... sudo -n /usr/bin/python3 -I daolab-restore.py --home /home/lab --skel /etc/skel
        --owner-uid <lab uid> --ciphertext /var/lib/daolab/restore/<public_id>.age
        --compression gzip --cap-bytes 536870912 --age /usr/local/bin/age  < S
    [--mountinfo /proc/self/mountinfo] (tests)   [--test-nonroot] (tests only; never the engine)

It prints exactly one JSON line on stdout and nothing on stderr:

    {"status": "restored"|"refused"|"partial", "reason": <code>, "files": n}

and exits 0 only for restored. The reason codes are a closed list (REASONS); nothing it prints
names a file or a path. `files` is the number of archive members restored (refused: 0).

Order:
  1. arguments (bad_args): every option exactly once; numbers are plain digits.
  2. root (not_root): S is read only by root (euid 0). --test-nonroot lifts this for the tests.
  3. compression (bad_compression): only "gzip" (hdr.json; task list section 5.8).
  4. paths (path_unsafe), the rules of daolab-capture.py: absolute, normalized, no control
     chars, not a system root, two levels deep; home != skel, neither inside the other; the
     ciphertext outside both.
  5. ciphertext (ciphertext_unsafe): named <32 hex>.age, a regular file (not a link) owned by
     the euid, mode 0600, one link, in a real 0700 directory owned by the euid (Q-E15).
  6. mounts (mount_under_home), home (home_missing, home_not_dir, home_owner): as capture.
  7. empty (home_not_empty, Q-RESTORE): the home must equal skel with daolab-capture.py's
     meaning (same names at every depth, same types, regular files byte-identical, symlink
     targets identical; FIFOs, sockets and devices never equal).
  8. S (bad_identity): stdin holds exactly one line ^AGE-SECRET-KEY-1[0-9A-Z]{58}$ (at most
     MAX_STDIN bytes). S stays in this process's memory and goes only to age's stdin.
  9. pass 1, nothing written: age -d -i - <ciphertext> (S on its stdin, then closed) -> gzip
     decompressed in-process -> tarfile streaming mode ("r|"); EVERY member is checked
     (Q-MEMBERS), the decrypted stream is read to its end (age reports a damaged file only
     there), and age must exit 0. Refusals: name_unsafe (absolute, "..", "." or empty parts,
     control chars), duplicate_member, type_unsafe (only regular files, dirs, symlinks,
     hardlinks), hardlink_unsafe (the target must be an earlier regular-file member),
     through_symlink (no member below a symlink member), symlink_escape (the target, walked from
     the member's dir, must stay inside the home and pass through no other symlink member),
     cap_exceeded (raw bytes or member sizes over --cap-bytes), gzip_failed, tar_format,
     age_failed (a wrong S lands here).
 10. pass 2: the same decryption again, into
       tar --numeric-owner --same-owner --same-permissions --no-overwrite-dir -C home -xf -
     (no --acls/--xattrs: ACLs and xattrs, security.capability included, are not restored in
     this version). The ciphertext must be the same file as in pass 1 and the decrypted stream
     the same bytes (stream_changed). Then setuid/setgid are cleared on everything in the home
     (also after a failure, whenever pass 2 started). Any non-zero exit, a changed stream or a
     failed clear is `partial`.
 11. finally, in every case: the ciphertext is deleted (only a regular file with the expected
     name), and child processes are stopped. SIGTERM/SIGINT/SIGHUP (ssh going away) stop the
     children and report `interrupted` (partial once pass 2 started).

Children run with a fixed environment (no TAR_OPTIONS from the caller).
"""
import argparse
import errno
import hashlib
import json
import os
import posixpath
import re
import signal
import stat
import subprocess
import sys
import tarfile
import zlib

TAR = "/usr/bin/tar"
CHILD_ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"}
CHUNK = 1 << 16
MOUNTINFO_MAX = 16 << 20
MAX_STDIN = 128

REASONS = ("ok", "bad_args", "not_root", "bad_compression", "path_unsafe", "ciphertext_unsafe",
           "mount_under_home", "home_missing", "home_not_dir", "home_owner", "home_not_empty",
           "bad_identity", "age_failed", "gzip_failed", "tar_format", "name_unsafe",
           "type_unsafe", "symlink_escape", "through_symlink", "hardlink_unsafe",
           "duplicate_member", "cap_exceeded", "tar_failed", "stream_changed", "clear_failed",
           "interrupted")
IDENTITY_RE = re.compile(rb"AGE-SECRET-KEY-1[0-9A-Z]{58}")
DIGITS_RE = re.compile(r"[0-9]{1,20}")
CIPHERTEXT_RE = re.compile(r"[0-9a-f]{32}\.age")
FORBIDDEN = frozenset(("/", "/root", "/etc", "/home", "/usr", "/var"))
_ESCAPE_RE = re.compile(rb"\\([0-7]{3})")
_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
_REGULAR = (tarfile.REGTYPE, tarfile.AREGTYPE)
_SUID_SGID = stat.S_ISUID | stat.S_ISGID


class Refused(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class Partial(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class _Interrupted(Exception):
    pass


# ---- 1. arguments -----------------------------------------------------------------------------

class _Parser(argparse.ArgumentParser):
    """argparse that never prints: every parse problem is bad_args."""

    def error(self, message):
        raise Refused("bad_args")

    def exit(self, status=0, message=None):
        raise Refused("bad_args")

    def print_usage(self, file=None):
        pass

    def print_help(self, file=None):
        pass


class _Once(argparse.Action):
    """Store a value; a repeated option is bad_args, not 'last one wins'."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.seen = False

    def __call__(self, parser, namespace, values, option_string=None):
        if self.seen:
            raise Refused("bad_args")
        self.seen = True
        setattr(namespace, self.dest, values)


def _parse(argv):
    p = _Parser(prog="daolab-restore", add_help=False, allow_abbrev=False)
    for name in ("--home", "--skel", "--owner-uid", "--ciphertext", "--compression",
                 "--cap-bytes", "--age"):
        p.add_argument(name, required=True, action=_Once)
    p.add_argument("--mountinfo", default="/proc/self/mountinfo", action=_Once)
    p.add_argument("--test-nonroot", action="store_true")
    a = p.parse_args(argv)
    for name in ("cap_bytes", "owner_uid"):
        if not DIGITS_RE.fullmatch(getattr(a, name)):
            raise Refused("bad_args")
    a.cap_bytes = int(a.cap_bytes)
    a.owner_uid = int(a.owner_uid)
    if a.cap_bytes < 1 or a.owner_uid > 0xFFFFFFFE:
        raise Refused("bad_args")
    for path in (a.age, a.mountinfo):
        if not _clean_abs(path):
            raise Refused("bad_args")
    return a


# ---- 4-5. paths ---------------------------------------------------------------------------------

def _clean_abs(path):
    """Absolute, normalized, no control characters, no '.' or '..' components."""
    if not path.startswith("/") or path.startswith("//"):
        return False
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in path):
        return False
    if os.path.normpath(path) != path:
        return False
    return not any(part in (".", "..") for part in path.split("/"))


def _sane(path):
    """_clean_abs, and not a system root: not in FORBIDDEN and at least two levels deep."""
    if not _clean_abs(path) or path in FORBIDDEN:
        return False
    return len([part for part in path.split("/") if part]) >= 2


def _within(path, top):
    return path == top or path.startswith(top + "/")


def _check_paths(a):
    if not (_sane(a.home) and _sane(a.skel) and _sane(a.ciphertext)):
        raise Refused("path_unsafe")
    if _within(a.home, a.skel) or _within(a.skel, a.home):
        raise Refused("path_unsafe")
    if _within(a.ciphertext, a.home) or _within(a.ciphertext, a.skel):
        raise Refused("path_unsafe")


def _ciphertext_named(path):
    """The only file this script ever deletes: <32 hex>.age at a clean absolute path."""
    return (isinstance(path, str) and _sane(path)
            and CIPHERTEXT_RE.fullmatch(os.path.basename(path)) is not None)


def _check_ciphertext(a):
    if not _ciphertext_named(a.ciphertext):
        raise Refused("ciphertext_unsafe")
    parent = os.path.dirname(a.ciphertext)
    try:
        pst, st = os.lstat(parent), os.lstat(a.ciphertext)
    except OSError:
        raise Refused("ciphertext_unsafe")
    if (not stat.S_ISDIR(pst.st_mode) or pst.st_uid != os.geteuid()
            or stat.S_IMODE(pst.st_mode) != 0o700):
        raise Refused("ciphertext_unsafe")
    if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1
            or stat.S_IMODE(st.st_mode) != 0o600):
        raise Refused("ciphertext_unsafe")
    real_parent = os.path.realpath(parent)
    for top in (a.home, os.path.realpath(a.home), a.skel, os.path.realpath(a.skel)):
        if _within(real_parent, top):
            raise Refused("path_unsafe")
    return st


# ---- 6. mounts and the home ---------------------------------------------------------------------

def _unescape(field):
    def one(m):
        n = int(m.group(1), 8)
        if n > 0xFF:
            raise ValueError("bad escape")
        return bytes((n,))
    return _ESCAPE_RE.sub(one, field)


def _mount_points(path):
    """The mount point (field 5) of every /proc/<pid>/mountinfo line, decoded."""
    with open(path, "rb") as fh:
        data = fh.read(MOUNTINFO_MAX + 1)
    if len(data) > MOUNTINFO_MAX or not data.strip():
        raise ValueError("mountinfo size")
    points = []
    for line in data.split(b"\n"):
        if not line:
            continue
        fields = line.split(b" ")
        # id parent major:minor root mount-point options [optional...] - fstype source super
        if len(fields) < 10 or b"-" not in fields[6:-2]:
            raise ValueError("mountinfo line")
        points.append(os.fsdecode(_unescape(fields[4])))
    return points


def _check_mounts(a):
    try:
        points = _mount_points(a.mountinfo)
    except (OSError, ValueError):
        raise Refused("mount_under_home")
    tops = {a.home, os.path.realpath(a.home)}
    for point in points:
        if any(_within(point, top) for top in tops):
            raise Refused("mount_under_home")


def _check_home(a):
    try:
        st = os.lstat(a.home)
    except (FileNotFoundError, NotADirectoryError):
        raise Refused("home_missing")
    except OSError:
        raise Refused("home_not_dir")
    if not stat.S_ISDIR(st.st_mode):
        raise Refused("home_not_dir")
    if st.st_uid != a.owner_uid:
        raise Refused("home_owner")


# ---- 7. the home equals skel (daolab-capture.py's meaning, copied) ------------------------------

def _open_regular(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError(errno.EINVAL, "not a regular file")
    return fd


def _same_bytes(a, b):
    fa = fb = None
    try:
        fa, fb = _open_regular(a), _open_regular(b)
        while True:
            ca, cb = os.read(fa, CHUNK), os.read(fb, CHUNK)
            if ca != cb:
                return False
            if not ca:
                return True
    except OSError:
        return False
    finally:
        for fd in (fa, fb):
            if fd is not None:
                os.close(fd)


def _same_tree(home, skel):
    """True only if home's tree equals skel's. Bounded by skel: names must match per level."""
    try:
        names = sorted(os.listdir(home))
        if names != sorted(os.listdir(skel)):
            return False
        for name in names:
            h, s = os.path.join(home, name), os.path.join(skel, name)
            sh, ss = os.lstat(h), os.lstat(s)
            if stat.S_IFMT(sh.st_mode) != stat.S_IFMT(ss.st_mode):
                return False
            if stat.S_ISDIR(sh.st_mode):
                if not _same_tree(h, s):
                    return False
            elif stat.S_ISLNK(sh.st_mode):
                if os.readlink(h) != os.readlink(s):
                    return False
            elif stat.S_ISREG(sh.st_mode):
                if sh.st_size != ss.st_size or not _same_bytes(h, s):
                    return False
            else:
                return False              # FIFOs, sockets, devices: never "empty"
    except (OSError, RecursionError):
        return False
    return True


# ---- 8. S ---------------------------------------------------------------------------------------

def _read_identity():
    """Exactly one identity line from stdin, bounded. Returns it with one trailing newline."""
    data = b""
    fd = sys.stdin.fileno()
    while len(data) <= MAX_STDIN:
        try:
            chunk = os.read(fd, MAX_STDIN + 1 - len(data))
        except OSError:
            raise Refused("bad_identity")
        if not chunk:
            break
        data += chunk
    if len(data) > MAX_STDIN:
        raise Refused("bad_identity")
    if data.endswith(b"\r\n"):
        data = data[:-2]
    elif data.endswith(b"\n"):
        data = data[:-1]
    if IDENTITY_RE.fullmatch(data) is None:
        raise Refused("bad_identity")
    return data + b"\n"


# ---- 9-10. decryption ---------------------------------------------------------------------------

def _stop(proc):
    if proc is None:
        return
    for pipe in (proc.stdin, proc.stdout):
        if pipe is not None:
            try:
                pipe.close()
            except OSError:
                pass
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait()
    except Exception:
        pass


def _age_rc(age):
    """age's own exit status: read what is left of its output (discarded) to EOF, then wait.
    Killing it first would make every failure look like an age failure."""
    try:
        while os.read(age.stdout.fileno(), CHUNK):
            pass
    except (OSError, ValueError):
        pass
    return age.wait()


def _age(a, identity, procs):
    """age -d -i - <ciphertext>, S written to its stdin and closed; returns the process."""
    try:
        p = subprocess.Popen([a.age, "-d", "-i", "-", a.ciphertext], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=CHILD_ENV,
                             close_fds=True)
    except (OSError, ValueError):
        raise Refused("age_failed")
    procs.append(p)
    try:
        p.stdin.write(identity)
        p.stdin.close()
    except OSError:
        raise Refused("age_failed")
    return p


class _Plain:
    """A file-like reader over age's stdout: gzip-decompressed in-process, the raw (tar) bytes
    counted against the cap and hashed. read() raises Refused(cap_exceeded / gzip_failed)."""

    def __init__(self, src, cap):
        self.src, self.cap = src, cap
        self.gz = zlib.decompressobj(31)
        self.buf = b""
        self.raw = 0
        self.sha = hashlib.sha256()
        self.done = False

    def _fill(self):
        while not self.buf and not self.done:
            try:
                chunk = os.read(self.src.fileno(), CHUNK)
            except OSError:
                raise Refused("age_failed")
            if not chunk:
                if not self.gz.eof:
                    raise Refused("gzip_failed")
                self.done = True
                break
            if self.gz.eof:
                raise Refused("gzip_failed")             # data after the gzip stream
            try:
                out = self.gz.decompress(chunk)
            except zlib.error:
                raise Refused("gzip_failed")
            if self.gz.unused_data:
                raise Refused("gzip_failed")
            self.raw += len(out)
            if self.raw > self.cap:
                raise Refused("cap_exceeded")
            self.sha.update(out)
            self.buf = out

    def read(self, n=-1):
        out = b""
        while n < 0 or len(out) < n:
            self._fill()
            if not self.buf:
                break
            take = len(self.buf) if n < 0 else min(n - len(out), len(self.buf))
            out, self.buf = out + self.buf[:take], self.buf[take:]
        return out

    def drain(self):
        while True:
            self.buf = b""
            self._fill()
            if not self.buf:
                return


def _rel(name):
    """A member name as a relative path inside the home, or None if it is unsafe."""
    if name == ".":
        return "."
    if name.startswith("./"):
        name = name[2:]
    if not name or name.startswith("/"):
        return None
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in name):
        return None
    parts = name.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return None
    return name


def _prefixes(rel):
    parts = rel.split("/")
    return ["/".join(parts[:i]) for i in range(1, len(parts))]


def _target_ok(rel, target, symlinks):
    """A symlink target, walked from the member's dir: stays inside the home and passes through
    no symlink member (only its last component may itself be one)."""
    if not target or target.startswith("/"):
        return False
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in target):
        return False
    stack = [p for p in posixpath.dirname(rel).split("/") if p]
    parts = [p for p in target.split("/") if p not in ("", ".")]
    for i, part in enumerate(parts):
        if part == "..":
            if not stack:
                return False
            stack.pop()
            continue
        stack.append(part)
        if i < len(parts) - 1 and "/".join(stack) in symlinks:
            return False
    return True


def _inspect(a, identity, procs):
    """Pass 1: every member checked, nothing written. Returns (members, sha256 of the stream)."""
    age = _age(a, identity, procs)
    plain = _Plain(age.stdout, a.cap_bytes)
    seen, regular, symlinks, dirs = set(), set(), {}, set()
    count, total, first = 0, 0, True
    try:
        try:
            tar = tarfile.open(fileobj=plain, mode="r|")
            for m in tar:
                rel = _rel(m.name)
                if rel is None:
                    raise Refused("name_unsafe")
                if rel == ".":
                    if not first or m.type != tarfile.DIRTYPE:
                        raise Refused("name_unsafe")
                    first = False
                    if "." in seen:
                        raise Refused("duplicate_member")
                    seen.add(".")
                    continue
                first = False
                if rel in seen:
                    raise Refused("duplicate_member")
                seen.add(rel)
                if m.type in _REGULAR:
                    regular.add(rel)
                    total += m.size
                    if total > a.cap_bytes:
                        raise Refused("cap_exceeded")
                elif m.type == tarfile.DIRTYPE:
                    dirs.add(rel)
                elif m.type == tarfile.SYMTYPE:
                    symlinks[rel] = m.linkname
                elif m.type == tarfile.LNKTYPE:
                    target = _rel(m.linkname)
                    if target is None or target == "." or target not in regular:
                        raise Refused("hardlink_unsafe")
                else:
                    raise Refused("type_unsafe")
                count += 1
            plain.drain()
        except Refused as r:
            if r.reason in ("gzip_failed", "age_failed") and _age_rc(age) != 0:
                raise Refused("age_failed")
            raise
        except (tarfile.TarError, EOFError, ValueError, UnicodeError):
            if _age_rc(age) != 0:
                raise Refused("age_failed")
            raise Refused("tar_format")
        if age.wait() != 0:
            raise Refused("age_failed")
    finally:
        _stop(age)
    for rel in seen:
        if any(p in symlinks for p in _prefixes(rel)):
            raise Refused("through_symlink")
    for rel, target in symlinks.items():
        if not _target_ok(rel, target, symlinks):
            raise Refused("symlink_escape")
    return count, plain.sha.hexdigest()


def _clear_special_bits(home):
    """setuid/setgid off on every regular file and directory in the home, never through a link.
    Returns False if one could not be cleared."""
    ok = True
    for dirpath, dirnames, filenames in os.walk(home, followlinks=False):
        for name in [None] + dirnames + filenames:
            path = dirpath if name is None else os.path.join(dirpath, name)
            if name is None and dirpath != home:
                continue
            try:
                st = os.lstat(path)
            except OSError:
                ok = False
                continue
            if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
                continue
            if not st.st_mode & _SUID_SGID:
                continue
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
            if stat.S_ISDIR(st.st_mode):
                flags |= os.O_DIRECTORY
            try:
                fd = os.open(path, flags)
            except OSError:
                ok = False
                continue
            try:
                now = os.fstat(fd)
                if (now.st_dev, now.st_ino) != (st.st_dev, st.st_ino):
                    ok = False
                    continue
                os.fchmod(fd, stat.S_IMODE(now.st_mode) & ~_SUID_SGID)
            except OSError:
                ok = False
            finally:
                os.close(fd)
    return ok


def _extract(a, identity, procs, expect_sha, ct_stat):
    """Pass 2: the same decryption into GNU tar. Raises Partial on any failure."""
    try:
        now = os.lstat(a.ciphertext)
    except OSError:
        raise Refused("ciphertext_unsafe")
    if (now.st_dev, now.st_ino, now.st_size) != (ct_stat.st_dev, ct_stat.st_ino, ct_stat.st_size):
        raise Refused("ciphertext_unsafe")              # swapped between the passes
    age = _age(a, identity, procs)
    try:
        tar = subprocess.Popen([TAR, "--numeric-owner", "--same-owner", "--same-permissions",
                                "--no-overwrite-dir", "-C", a.home, "-xf", "-"],
                               stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, env=CHILD_ENV, close_fds=True)
    except (OSError, ValueError):
        raise Partial("tar_failed")
    procs.append(tar)
    plain = _Plain(age.stdout, a.cap_bytes)
    reason = None
    try:
        while True:
            data = plain.read(CHUNK)
            if not data:
                break
            tar.stdin.write(data)
    except Refused as r:
        reason = r.reason
    except OSError:
        reason = "tar_failed"
    try:
        tar.stdin.close()
    except OSError:
        reason = reason or "tar_failed"
    tar_rc, age_rc = tar.wait(), age.wait()
    if age_rc != 0:
        raise Partial("age_failed")
    if reason is not None:
        raise Partial(reason)
    if tar_rc != 0:
        raise Partial("tar_failed")
    if plain.sha.hexdigest() != expect_sha:
        raise Partial("stream_changed")


# ---- main -------------------------------------------------------------------------------------

def _doc(status, reason, files=0):
    return {"status": status, "reason": reason, "files": files}


def _run(argv, ctx):
    ctx["stage"] = "bad_args"
    a = _parse(argv)
    if _ciphertext_named(a.ciphertext):
        ctx["ciphertext"] = a.ciphertext
    ctx["stage"] = "not_root"
    if os.geteuid() != 0 and not a.test_nonroot:
        raise Refused("not_root")
    ctx["stage"] = "bad_compression"
    if a.compression != "gzip":
        raise Refused("bad_compression")
    ctx["stage"] = "path_unsafe"
    _check_paths(a)
    ctx["stage"] = "ciphertext_unsafe"
    ct_stat = _check_ciphertext(a)
    ctx["stage"] = "mount_under_home"
    _check_mounts(a)
    ctx["stage"] = "home_not_dir"
    _check_home(a)
    ctx["stage"] = "home_not_empty"
    if not _same_tree(a.home, a.skel):
        raise Refused("home_not_empty")
    ctx["stage"] = "bad_identity"
    identity = _read_identity()
    try:
        ctx["stage"] = "tar_format"
        count, sha = _inspect(a, identity, ctx["procs"])
        ctx["files"] = count
        ctx["stage"] = "tar_failed"
        ctx["home"] = a.home                      # pass 2 starts: from here on it is partial
        _extract(a, identity, ctx["procs"], sha, ct_stat)
    finally:
        del identity                               # Python can't zero memory; drop the reference
    return _doc("restored", "ok", count)


def _on_signal(signum, frame):
    for s in _SIGNALS:
        signal.signal(s, signal.SIG_IGN)          # one interrupt; cleanup runs undisturbed
    raise _Interrupted()


def _delete_ciphertext(path):
    if path is None:
        return
    try:
        if stat.S_ISREG(os.lstat(path).st_mode):
            os.unlink(path)
    except OSError:
        pass


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    ctx = {"stage": "bad_args", "procs": [], "home": None, "ciphertext": None, "files": 0}
    old = {s: signal.signal(s, _on_signal) for s in _SIGNALS}
    outcome = None

    def failed(reason):
        # once pass 2 started the home may hold part of the archive: partial, never refused
        if ctx["home"]:
            return _doc("partial", reason, ctx["files"])
        return _doc("refused", reason)

    def cleanup():
        for p in ctx["procs"]:
            _stop(p)
        cleared = _clear_special_bits(ctx["home"]) if ctx["home"] else True
        _delete_ciphertext(ctx["ciphertext"])
        return cleared

    try:
        try:
            try:
                outcome = _run(argv, ctx)
            except Refused as r:
                outcome = failed(r.reason)
            except Partial as p:
                outcome = _doc("partial", p.reason, ctx["files"])
            except _Interrupted:
                outcome = failed("interrupted")
            except Exception:
                outcome = failed(ctx["stage"])
        finally:
            if not cleanup():
                outcome = _doc("partial", "clear_failed", ctx["files"])
    except _Interrupted:                          # a signal during the cleanup itself
        cleanup()
        outcome = failed("interrupted")
    finally:
        for s, handler in old.items():
            signal.signal(s, handler)
    doc = outcome or failed("interrupted")
    sys.stdout.write(json.dumps(doc) + "\n")
    sys.stdout.flush()
    return 0 if doc["status"] == "restored" else 1


if __name__ == "__main__":
    sys.exit(main())
