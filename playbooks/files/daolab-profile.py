#!/usr/bin/python3
"""daolab-profile.py - record the board state worth restoring, and put it back (B-111a).

Runs as root on the DPU (design v1.1 section 6, restore step 4), with Python 3.10 standard
library only (E-3), in one of two explicit modes:

    python3 -I daolab-profile.py --mode=capture --usecase=<name> --hw-class=<name or empty>
        --role=<role>=<bdf> ... [--unsafe-role= --unsafe-id= --unsafe-driver= ...] [--sysfs=/sys]
    python3 -I daolab-profile.py --mode=replay --usecase=<the booking's> --profile=<file>
        --role=<role>=<bdf> ... --replay-role=<role> ... --hugepage-kb=524288
        --hugepage-min=2 --hugepage-max=24 [--unsafe-...] [--sysfs=/sys] [--procfs=/proc]
        [--vfio-dir=/dev/vfio] [--marker=/run/daolab/profile-applied]

It runs no command: everything is a sysfs read or write. VF counts are recorded and never
replayed (sriov_numvfs is never written).

What is unsafe: the roles, ids and drivers in UNSAFE_* below plus the --unsafe-* options (they can
only add). An id or driver is always the LIVE one, read from the board: a wrong address in the
inventory or in a profile can't get past it.

capture  Read-only. Prints the profile itself, closed schema daolab-profile/1:
             {"schema", "hw_class", "usecase", "devices": [{"role", "bdf", "id", "driver"}],
              "hugepages": {"<kB>": n}, "vf_counts": {"<role>": n}}
         devices sorted by role; driver "" = bound to none. Left out: a role that is unsafe (by
         name, live id or live driver) and a device the board doesn't have. Anything unreadable
         or oddly shaped: {"status": "refused", "reason": <code>} and exit 1.

replay   The profile was recorded on a board its user was root on, so it is untrusted: it never
         picks an address (the inventory's must equal it), and a driver must be in ROLE_DRIVERS
         (driver_override skips the kernel's own id match). Prints
             {"status", "reason", "bound", "unsafe", "skipped", "mismatch"}   (counts only)
         applied   everything matches, read back; the marker was written last. Exit 0.
         skipped   the profile's use case is not the booking's; nothing written. Exit 0.
         refused   nothing written: bad arguments, not exactly the schema, a driver that needs
                   hugepages with none recorded (Rama, 23 Nov), or the old marker can't go.
         partial   something is not as recorded. No marker. The reason is the first problem.
         Order: validate, remove the old marker, hugepages, devices, read it all back, marker.
         Per device: an unsafe one is counted and never touched, the others continue. A role not
         in --replay-role is skipped: only the use case that takes a device at deploy gives it
         back at cleanup. Otherwise address, live id and driver must fit the role. If the driver
         differs, the new one must be registered (else the device would end with none) and no
         process may hold the device's VFIO group (an unbind can wait for it); a holder is never
         killed. Bind = unbind, driver_override, drivers_probe; to "" = unbind, clear override.
         Hugepages: only the --hugepage-kb pool is written (cleanup gives back no other), only
         within --hugepage-min..max, never clamped. Other sizes must already match. A hugepage
         problem stops the binds. Nothing is rolled back; the caller quarantines.
         The marker holds the sha256 of the profile as canonical JSON (sorted keys, no spaces).

One JSON line on stdout, nothing on stderr, never a path or a value read from the board or
the profile in a replay or a refusal. Run it with `python3 -I`.
"""
import argparse
import hashlib
import json
import os
import re
import stat
import sys
import time

SCHEMA = "daolab-profile/1"
UNSAFE_ROLES = ("sdp_pf", "pem")
UNSAFE_IDS = ("177d:a065", "177d:a06c")
UNSAFE_DRIVERS = ("rvu_af",)
# The only drivers a replay may bind, by role. A role that is not here is never rebound.
ROLE_DRIVERS = {"rpm_pf_a": ("rvu_nicpf", "vfio-pci"), "rpm_pf_b": ("rvu_nicpf", "vfio-pci"),
                "ml": ("", "vfio-pci")}
NEEDS_HUGEPAGES = ("vfio-pci",)

PROFILE_MAX = 1 << 16
DEVICES_MAX = 32
COUNT_MAX = 2 ** 31 - 1
VF_MAX = 65535
WAIT_SEC = 5.0                              # how long a bind or unbind may take to show

REPLAY_REASONS = ("ok", "bad_args", "bad_profile", "usecase_differs", "hugepages_missing",
                  "marker_failed", "unsafe_device", "device_mismatch", "device_busy",
                  "driver_missing", "hugepages_limit", "hugepages_mismatch",
                  "readback_mismatch", "write_failed", "read_failed")
COUNTS = ("bound", "unsafe", "skipped", "mismatch")
TOP_KEYS = {"schema", "hw_class", "usecase", "devices", "hugepages", "vf_counts"}
DEVICE_KEYS = {"role", "bdf", "id", "driver"}

NAME_RE = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")               # service/catalog.py KEBAB
ROLE_RE = re.compile(r"[a-z][a-z0-9_]{0,31}")
BDF_RE = re.compile(r"[0-9a-f]{4}:[0-9a-f]{2}:[01][0-9a-f]\.[0-7]")
ID_RE = re.compile(r"[0-9a-f]{4}:[0-9a-f]{4}")
HEX_RE = re.compile(r"0x([0-9a-f]{4})")
DRIVER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
SIZE_RE = re.compile(r"[1-9][0-9]{0,9}")
NUM_RE = re.compile(r"[0-9]{1,10}")
POOL_RE = re.compile(r"hugepages-([1-9][0-9]{0,9})kB")


class Refused(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


# ---- arguments ----------------------------------------------------------------------------

class _Parser(argparse.ArgumentParser):
    """argparse that never prints: every parse problem is bad_args."""

    def error(self, message):
        raise Refused("bad_args")

    def exit(self, status=0, message=None):
        raise Refused("bad_args")


class _Once(argparse.Action):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.seen = False

    def __call__(self, parser, namespace, values, option_string=None):
        if self.seen:
            raise Refused("bad_args")
        self.seen = True
        setattr(namespace, self.dest, values)


def _need(ok):
    if not ok:
        raise Refused("bad_args")


def _clean_abs(path):
    return (path.startswith("/") and not path.startswith("//") and path != "/"
            and not any(ord(c) < 0x20 or ord(c) == 0x7F for c in path)
            and os.path.normpath(path) == path)


def _mode_of(argv):
    """The mode asked for, only to pick the output shape of a refusal (never trusted)."""
    return "capture" if "--mode=capture" in argv else "replay"


def _parse(argv):
    mode = _mode_of(argv)
    p = _Parser(prog="daolab-profile", add_help=False, allow_abbrev=False)
    p.add_argument("--mode", required=True, action=_Once)
    p.add_argument("--usecase", required=True, action=_Once)
    p.add_argument("--sysfs", default="/sys", action=_Once)
    for name in ("--role", "--unsafe-role", "--unsafe-id", "--unsafe-driver"):
        p.add_argument(name, default=[], action="append")
    if mode == "capture":
        p.add_argument("--hw-class", required=True, action=_Once)
    else:
        p.add_argument("--replay-role", default=[], action="append")
        for name in ("--profile", "--hugepage-kb", "--hugepage-min", "--hugepage-max"):
            p.add_argument(name, required=True, action=_Once)
        p.add_argument("--procfs", default="/proc", action=_Once)
        p.add_argument("--vfio-dir", default="/dev/vfio", action=_Once)
        p.add_argument("--marker", default="/run/daolab/profile-applied", action=_Once)
    a = p.parse_args(argv)
    _need(a.mode == mode and _name_ok(a.usecase) and _clean_abs(a.sysfs))
    a.roles = {}
    for item in a.role:
        role, _, bdf = item.partition("=")
        _need(ROLE_RE.fullmatch(role) and BDF_RE.fullmatch(bdf))
        _need(role not in a.roles and bdf not in a.roles.values())
        a.roles[role] = bdf
    _need(all(ROLE_RE.fullmatch(x) for x in a.unsafe_role))
    _need(all(ID_RE.fullmatch(x) for x in a.unsafe_id))
    _need(all(DRIVER_RE.fullmatch(x) for x in a.unsafe_driver))
    a.unsafe_roles = set(UNSAFE_ROLES) | set(a.unsafe_role)
    a.unsafe_ids = set(UNSAFE_IDS) | set(a.unsafe_id)
    a.unsafe_drivers = set(UNSAFE_DRIVERS) | set(a.unsafe_driver)
    if mode == "capture":
        _need(a.hw_class == "" or _name_ok(a.hw_class))
        return a
    _need(all(ROLE_RE.fullmatch(x) for x in a.replay_role))
    _need(all(_clean_abs(x) for x in (a.profile, a.procfs, a.vfio_dir, a.marker)))
    _need(SIZE_RE.fullmatch(a.hugepage_kb))
    _need(NUM_RE.fullmatch(a.hugepage_min) and NUM_RE.fullmatch(a.hugepage_max))
    a.hugepage_min, a.hugepage_max = int(a.hugepage_min), int(a.hugepage_max)
    _need(a.hugepage_min <= a.hugepage_max <= COUNT_MAX)
    return a


# ---- the closed schema --------------------------------------------------------------------

def _name_ok(x):
    return isinstance(x, str) and len(x) <= 64 and NAME_RE.fullmatch(x) is not None


def _shape(x, regex):
    return isinstance(x, str) and regex.fullmatch(x) is not None


def _count_ok(x, top):
    return type(x) is int and 0 <= x <= top


def _valid(doc):
    """True only for exactly daolab-profile/1."""
    if not isinstance(doc, dict) or set(doc) != TOP_KEYS or doc["schema"] != SCHEMA:
        return False
    if not (_name_ok(doc["usecase"]) and (doc["hw_class"] == "" or _name_ok(doc["hw_class"]))):
        return False
    devices, pages, vfs = doc["devices"], doc["hugepages"], doc["vf_counts"]
    if not (isinstance(devices, list) and len(devices) <= DEVICES_MAX
            and isinstance(pages, dict) and isinstance(vfs, dict)):
        return False
    for d in devices:
        if not (isinstance(d, dict) and set(d) == DEVICE_KEYS and _shape(d["role"], ROLE_RE)
                and _shape(d["bdf"], BDF_RE) and _shape(d["id"], ID_RE)
                and (d["driver"] == "" or _shape(d["driver"], DRIVER_RE))):
            return False
    roles = {d["role"] for d in devices}
    if len(roles) != len(devices) or len({d["bdf"] for d in devices}) != len(devices):
        return False
    return (all(SIZE_RE.fullmatch(k) and _count_ok(v, COUNT_MAX) for k, v in pages.items())
            and all(k in roles and _count_ok(v, VF_MAX) for k, v in vfs.items()))


def _no_duplicates(pairs):
    doc = dict(pairs)
    if len(doc) != len(pairs):
        raise ValueError("duplicate key")
    return doc


def _load_profile(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid():
                raise Refused("bad_profile")
            data = fh.read(PROFILE_MAX + 1)
        if len(data) > PROFILE_MAX:
            raise Refused("bad_profile")
        doc = json.loads(data.decode("utf-8"), object_pairs_hook=_no_duplicates)
    except (OSError, ValueError, RecursionError):
        raise Refused("bad_profile") from None
    if not _valid(doc):
        raise Refused("bad_profile")
    return doc


def _sha(doc):
    data = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


# ---- the board ----------------------------------------------------------------------------

def _read(path):
    with open(path, "rb") as fh:
        return fh.read(4096).decode("ascii").strip()


def _sysfs_write(path, text):
    """Write an existing sysfs file (never creates one, never through a link)."""
    fd = os.open(path, os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        os.write(fd, text.encode("ascii"))
    finally:
        os.close(fd)


def _put(path, text):
    try:
        _sysfs_write(path, text)
    except OSError:
        raise Refused("write_failed") from None


class Pci:
    def __init__(self, a):
        self.a = a
        self.top = os.path.join(a.sysfs, "bus", "pci")

    def path(self, bdf, *parts):
        return os.path.join(self.top, "devices", bdf, *parts)

    def there(self, bdf):
        return os.path.isdir(self.path(bdf))

    def id(self, bdf):
        both = [HEX_RE.fullmatch(_read(self.path(bdf, n))) for n in ("vendor", "device")]
        if None in both:
            raise ValueError("id")
        return ":".join(m.group(1) for m in both)

    def driver(self, bdf):
        """The live driver's name, "" when the device has none."""
        try:
            return os.path.basename(os.readlink(self.path(bdf, "driver")))
        except FileNotFoundError:
            return ""

    def unsafe(self, bdf):
        """By what the board says now, not by what anyone configured."""
        return (self.id(bdf) in self.a.unsafe_ids
                or self.driver(bdf) in self.a.unsafe_drivers)

    def registered(self, driver):
        return os.path.isdir(os.path.join(self.top, "drivers", driver))

    def held(self, bdf):
        """Does a process hold the device's VFIO group? Unknown counts as held."""
        try:
            group = os.path.basename(os.readlink(self.path(bdf, "iommu_group")))
        except FileNotFoundError:
            return self.driver(bdf) == "vfio-pci"
        node = os.path.join(self.a.vfio_dir, group)
        for pid in os.listdir(self.a.procfs):
            if not pid.isdigit():
                continue
            fds = os.path.join(self.a.procfs, pid, "fd")
            try:
                names = os.listdir(fds)
            except (FileNotFoundError, NotADirectoryError, ProcessLookupError):
                continue                                    # the process ended
            for name in names:
                try:
                    if os.readlink(os.path.join(fds, name)) == node:
                        return True
                except (FileNotFoundError, ProcessLookupError):
                    continue
        return False

    def wait(self, bdf, driver):
        end = time.monotonic() + WAIT_SEC
        while self.driver(bdf) != driver:
            if time.monotonic() >= end:
                return False
            time.sleep(0.05)
        return True

    def bind(self, bdf, driver):
        """Move the device to `driver` ("" = none). True when the board reads back so."""
        current = self.driver(bdf)
        if current:
            _put(os.path.join(self.top, "drivers", current, "unbind"), bdf + "\n")
            if not self.wait(bdf, ""):
                return False
        _put(self.path(bdf, "driver_override"), driver + "\n")
        if driver:
            _put(os.path.join(self.top, "drivers_probe"), bdf + "\n")
        return self.wait(bdf, driver)


def _pool(a, kb):
    return os.path.join(a.sysfs, "kernel", "mm", "hugepages", f"hugepages-{kb}kB",
                        "nr_hugepages")


def _pages(a, kb):
    """The pool's live page count, None when the board has no such size."""
    try:
        text = _read(_pool(a, kb))
    except FileNotFoundError:
        return None
    if not NUM_RE.fullmatch(text):
        raise ValueError("count")
    return int(text)


# ---- capture ------------------------------------------------------------------------------

def _capture(a):
    pci = Pci(a)
    devices, vfs, pages = [], {}, {}
    for role in sorted(a.roles):
        bdf = a.roles[role]
        if role in a.unsafe_roles or not pci.there(bdf) or pci.unsafe(bdf):
            continue
        devices.append({"role": role, "bdf": bdf, "id": pci.id(bdf), "driver": pci.driver(bdf)})
        try:
            text = _read(pci.path(bdf, "sriov_numvfs"))
        except FileNotFoundError:
            continue                                        # no SR-IOV on this device
        if not NUM_RE.fullmatch(text):
            raise ValueError("numvfs")
        vfs[role] = int(text)
    top = os.path.join(a.sysfs, "kernel", "mm", "hugepages")
    sizes = [m.group(1) for m in map(POOL_RE.fullmatch, os.listdir(top)) if m]
    for kb in sorted(sizes, key=int):
        n = _pages(a, kb)
        if n is None:
            raise ValueError("pool")
        pages[kb] = n
    doc = {"schema": SCHEMA, "hw_class": a.hw_class, "usecase": a.usecase, "devices": devices,
           "hugepages": pages, "vf_counts": vfs}
    if not _valid(doc):
        raise ValueError("shape")
    return doc


# ---- replay -------------------------------------------------------------------------------

class Run:
    """One replay's counts, and the first problem it met."""

    def __init__(self):
        self.n = dict.fromkeys(COUNTS, 0)
        self.reason = "ok"
        self.started = False                # True once the old marker is gone

    def problem(self, reason, count="mismatch"):
        self.n[count] += 1
        if self.reason == "ok":
            self.reason = reason

    def doc(self, status, reason):
        return {"status": status, "reason": reason, **self.n}


def _clear_marker(a):
    """The marker's directory is ours alone, and no old marker is left in it."""
    parent = os.path.dirname(a.marker)
    try:
        try:
            os.mkdir(parent, 0o755)
        except FileExistsError:
            pass
        st = os.lstat(parent)
        if (not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid()
                or stat.S_IMODE(st.st_mode) & 0o002):
            raise Refused("marker_failed")
        for path in (a.marker, a.marker + ".tmp"):
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
    except OSError:
        raise Refused("marker_failed") from None


def _write_marker(a, sha):
    tmp = a.marker + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644)
    try:
        os.write(fd, (sha + "\n").encode("ascii"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, a.marker)


def _replay_pages(a, profile, run):
    """Only the --hugepage-kb pool is written. True when every recorded size matches."""
    good = True
    for kb, want in profile["hugepages"].items():
        live = _pages(a, kb)
        if kb == a.hugepage_kb and not a.hugepage_min <= want <= a.hugepage_max:
            run.problem("hugepages_limit")
            good = False
            continue
        if live != want and live is not None and kb == a.hugepage_kb:
            _put(_pool(a, kb), f"{want}\n")
            live = _pages(a, kb)
        if live != want:
            run.problem("hugepages_mismatch")
            good = False
    return good


def _replay_device(a, pci, d, run, may_bind):
    """Returns True when the device is one this replay vouches for (read back at the end)."""
    role, bdf, want = d["role"], d["bdf"], d["driver"]
    known = {bdf, a.roles.get(role, bdf)}
    if role in a.unsafe_roles or any(pci.there(x) and pci.unsafe(x) for x in known):
        run.problem("unsafe_device", "unsafe")
        return False
    if role not in a.replay_role:
        run.n["skipped"] += 1
        return False
    if (a.roles.get(role) != bdf or not pci.there(bdf) or pci.id(bdf) != d["id"]
            or want in a.unsafe_drivers or want not in ROLE_DRIVERS.get(role, ())):
        run.problem("device_mismatch")
        return False
    if pci.driver(bdf) == want:
        return True
    if not may_bind:
        run.problem("hugepages_mismatch")
        return False
    if want and not pci.registered(want):
        run.problem("driver_missing")
        return False
    if pci.held(bdf):
        run.problem("device_busy")
        return False
    if pci.unsafe(bdf):                                     # again, right before the unbind
        run.problem("unsafe_device", "unsafe")
        return False
    if not pci.bind(bdf, want):
        run.problem("readback_mismatch")
        return False
    run.n["bound"] += 1
    return True


def _replay(a, run):
    profile = _load_profile(a.profile)
    if profile["usecase"] != a.usecase:
        return run.doc("skipped", "usecase_differs")
    if (any(d["driver"] in NEEDS_HUGEPAGES for d in profile["devices"])
            and not any(profile["hugepages"].values())):
        raise Refused("hugepages_missing")
    _clear_marker(a)
    run.started = True
    pci = Pci(a)
    may_bind = _replay_pages(a, profile, run)
    mine = [d for d in profile["devices"] if _replay_device(a, pci, d, run, may_bind)]
    for d in mine:                                          # everything again, at the end
        if pci.driver(d["bdf"]) != d["driver"]:
            run.problem("readback_mismatch")
    if may_bind:
        for kb, want in profile["hugepages"].items():
            if _pages(a, kb) != want:
                run.problem("hugepages_mismatch")
    if run.reason != "ok":
        return run.doc("partial", run.reason)
    try:
        _write_marker(a, _sha(profile))
    except OSError:
        return run.doc("partial", "marker_failed")
    return run.doc("applied", "ok")


# ---- main ---------------------------------------------------------------------------------

def _run_capture(argv):
    try:
        return _capture(_parse(argv)), 0
    except Refused as r:
        reason = r.reason
    except Exception:
        reason = "read_failed"
    return {"status": "refused", "reason": reason}, 1


def _run_replay(argv):
    run = Run()
    try:
        doc = _replay(_parse(argv), run)
    except Exception as e:
        reason = e.reason if isinstance(e, Refused) else "read_failed"
        if run.started:                                     # the first problem stays the reason
            run.problem(reason)
            doc = run.doc("partial", run.reason)
        else:
            doc = run.doc("refused", reason)
    return doc, 0 if doc["status"] in ("applied", "skipped") else 1


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    doc, rc = (_run_capture if _mode_of(argv) == "capture" else _run_replay)(argv)
    sys.stdout.write(json.dumps(doc) + "\n")
    sys.stdout.flush()
    return rc


if __name__ == "__main__":
    sys.exit(main())
