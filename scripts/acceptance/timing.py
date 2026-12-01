#!/usr/bin/env python3
"""timing.py - does a full-size save fit the cleanup window? (B-114-tools; design v1.1 section
10.2; errata E-8). Run by hand, in this order (scripts/acceptance/README.md):

  capture   on the board as dao-test (never root): makes a synthetic tree of random data
            (incompressible: the worst case) in /tmp/daolab-timing, then times
            daolab-capture.py sealing it. Leaves the sealed file there for the fetch.
  fetch     on the controller: times ansible.builtin.fetch with become, the way
            snapshot_capture.yml fetches (through slurp, base64 in memory). An scp time would be
            too good. The fetched copy is deleted.
  finish    on the board as dao-test: times daolab-wipe.py's wipe and its check, then removes
            /tmp/daolab-timing, also after a failure.
  compare   anywhere: adds the four times (and --other-sec, the rest of a cleanup job) and
            compares the sum with DAOLAB_CLEANUP_MIN and DAOLAB_JOB_TIMEOUT_SEC.

The 512 MiB cap is on the raw tar stream, and each file adds a 512-byte header. So the default
tree is 511 files of 1 MiB, the largest round tree that fits. The scripts under test are the
repo's own (--scripts). They run as dao-test on the synthetic home only, so root-only costs
(e.g. reading other users' files) are not in the times. Python 3.10 stdlib only. Prints numbers
only (name=value lines); a failure is one fixed line.
"""
import argparse
import json
import math
import os
import stat
import subprocess
import sys
import tempfile
import time

TMP = "/tmp"
WORK_NAME = "daolab-timing"
SEALED_NAME = "0" * 32 + ".age"
SEALED = f"{TMP}/{WORK_NAME}/out/{SEALED_NAME}"
FILES = 511
FILE_MIB = 1
CAP_BYTES = 512 << 20
STEP_TIMEOUT = 3600


class Failed(Exception):
    """str() is fixed text."""


def seconds(text):
    value = float(text)
    if not math.isfinite(value) or value < 0:
        raise ValueError
    return value


def positive(text):
    value = int(text)
    if value < 1:
        raise ValueError
    return value


def run_script(args, script, *options):
    """(seconds, report) of one of the repo's DPU scripts."""
    argv = [sys.executable, "-I", os.path.join(args.scripts, script), *options]
    start = time.monotonic()
    try:
        p = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, timeout=STEP_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        raise Failed(f"{script}: did not run or timed out") from None
    took = time.monotonic() - start
    try:
        report = json.loads(p.stdout)
        status = report["status"]
    except (ValueError, KeyError, TypeError):
        raise Failed(f"{script}: no report") from None
    if p.returncode != 0 or status not in ("saved", "wiped", "clean"):
        raise Failed(f"{script}: it did not succeed")
    return took, report


def work_dir(args):
    return os.path.join(os.path.abspath(args.tmp), WORK_NAME)


def check_ours(work):
    try:
        st = os.lstat(work)
    except OSError:
        raise Failed("the work dir is missing: run capture first") from None
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() \
            or stat.S_IMODE(st.st_mode) != 0o700:
        raise Failed("the work dir is not one this tool made: nothing was touched")


def remove_tree(path):
    """Remove the work dir (0700 and ours, see check_ours). Links are removed, not followed."""
    with os.scandir(path) as it:
        entries = list(it)
    for e in entries:
        if e.is_dir(follow_symlinks=False):
            remove_tree(e.path)
        else:
            os.unlink(e.path)
    os.rmdir(path)


def common(args, home):
    return ["--home", home, "--skel", os.path.abspath(args.skel), "--owner-uid",
            str(os.geteuid())]


def capture(args):
    if os.geteuid() == 0:
        raise Failed("run it as dao-test, not as root")
    size = args.files * (FILE_MIB << 20)
    vfs = os.statvfs(args.tmp)
    if vfs.f_bavail * vfs.f_frsize < 3 * size:
        raise Failed("less free space than three times the tree")
    work = work_dir(args)
    try:
        os.mkdir(work, 0o700)
    except OSError:
        raise Failed("the work dir exists already: run finish first") from None
    try:
        home, out = os.path.join(work, "home"), os.path.join(work, "out")
        os.mkdir(home, 0o700)
        os.mkdir(out, 0o700)
        for n in range(args.files):
            with open(os.path.join(home, f"f{n:04d}"), "xb") as fh:
                fh.write(os.urandom(FILE_MIB << 20))
        os.sync()
        took, report = run_script(
            args, "daolab-capture.py", *common(args, home), "--recipient", args.recipient,
            "--out", os.path.join(out, SEALED_NAME), "--cap-bytes", str(CAP_BYTES),
            "--age", args.age)
        raw, sealed = int(report["raw_bytes"]), int(report["age_bytes"])
    except BaseException:
        remove_tree(work)
        raise
    print(f"data_bytes={size}\nraw_bytes={raw}\nage_bytes={sealed}\ncapture_sec={took:.1f}")


def fetch(args):
    ansible = args.ansible or os.path.join(os.path.dirname(os.path.abspath(sys.executable)),
                                           "ansible")
    env = dict(os.environ)
    if args.ansible_config:
        env["ANSIBLE_CONFIG"] = os.path.abspath(args.ansible_config)
    if args.become_password_file:
        env["ANSIBLE_BECOME_PASSWORD_FILE"] = os.path.abspath(args.become_password_file)
    with tempfile.TemporaryDirectory(prefix="daolab-timing-", dir=args.dest_dir) as d:
        dest = os.path.join(d, "fetched.age")
        argv = [ansible, "-i", args.inventory, args.dpu, "-b", "-m", "ansible.builtin.fetch",
                "-a", f"src={SEALED} dest={dest} flat=true"]
        start = time.monotonic()
        try:
            p = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=STEP_TIMEOUT, env=env)
        except (OSError, subprocess.TimeoutExpired):
            raise Failed("fetch: did not run or timed out") from None
        took = time.monotonic() - start
        if p.returncode != 0 or not os.path.isfile(dest) or not os.path.getsize(dest):
            raise Failed("fetch: it did not succeed")
        print(f"bytes={os.path.getsize(dest)}\nfetch_sec={took:.1f}")


def finish(args):
    if os.geteuid() == 0:
        raise Failed("run it as dao-test, not as root")
    work = work_dir(args)
    check_ours(work)
    try:
        home = os.path.join(work, "home")
        wipe, _ = run_script(args, "daolab-wipe.py", "--mode", "wipe", *common(args, home))
        verify, _ = run_script(args, "daolab-wipe.py", "--mode", "check", *common(args, home))
    finally:
        remove_tree(work)
    print(f"wipe_sec={wipe:.1f}\nverify_sec={verify:.1f}")


def compare(args):
    total = (args.capture_sec + args.fetch_sec + args.wipe_sec + args.verify_sec
             + args.other_sec)
    window = args.cleanup_min * 60
    fits = total < window and total < args.job_timeout_sec
    print(f"total_sec={total:.1f}\ncleanup_window_sec={window}\n"
          f"job_timeout_sec={args.job_timeout_sec}\n"
          f"margin_sec={min(window, args.job_timeout_sec) - total:.1f}\nfits={int(fits)}")
    return 0 if fits else 1


def parser():
    p = argparse.ArgumentParser(description="Time a full-size save (see README.md).")
    sub = p.add_subparsers(dest="action", required=True)
    board = argparse.ArgumentParser(add_help=False)
    board.add_argument("--scripts", required=True, help="the dir with the daolab-*.py scripts")
    board.add_argument("--tmp", default=TMP)
    board.add_argument("--skel", default="/etc/skel")
    c = sub.add_parser("capture", parents=[board], help="on the board, as dao-test")
    c.add_argument("--recipient", required=True, help="any age1... recipient (public)")
    c.add_argument("--age", default="/usr/local/bin/age")
    c.add_argument("--files", type=positive, default=FILES, help="files of 1 MiB")
    f = sub.add_parser("fetch", help="on the controller")
    f.add_argument("--inventory", required=True)
    f.add_argument("--dpu", default="dpu-01")
    f.add_argument("--dest-dir", required=True, help="on the same disk as snapshot_root")
    f.add_argument("--ansible", help="default: next to this python")
    f.add_argument("--ansible-config", help="playbooks/ansible.cfg, as the runner uses")
    f.add_argument("--become-password-file", help="a path; ansible itself reads the file")
    sub.add_parser("finish", parents=[board], help="on the board, as dao-test")
    m = sub.add_parser("compare", help="anywhere")
    for name in ("capture", "fetch", "wipe", "verify"):
        m.add_argument(f"--{name}-sec", type=seconds, required=True)
    m.add_argument("--other-sec", type=seconds, default=0.0,
                   help="the rest of a cleanup job, e.g. cleanup_sec from aba.py")
    m.add_argument("--cleanup-min", type=positive, default=10)
    m.add_argument("--job-timeout-sec", type=positive, default=1800)
    return p


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        return {"capture": capture, "fetch": fetch, "finish": finish,
                "compare": compare}[args.action](args) or 0
    except Failed as e:
        print(f"FAIL: {e}")
    except KeyboardInterrupt:
        print("FAIL: interrupted")
    except Exception as e:                             # noqa: BLE001 - numbers only
        print(f"FAIL: unexpected {type(e).__name__}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
