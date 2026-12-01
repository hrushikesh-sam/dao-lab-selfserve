#!/usr/bin/env python3
"""plant_matrix.py - one harmless plant per tripwire class, each with its un-plant (B-114-tools;
design v1.1 section 10.2; task list Q-PLANTS).

  run      for each class: plant, check for exactly tripwire:<class>:1, un-plant, check for
           tripwire:ok
  hold     on an idle board: plant every class, check them all, and leave them. Then book a
           slot and end it: its cleanup must quarantine the setup
  recover  un-plant everything the log says is still there, then check for tripwire:ok

Run by hand on the controller, with the board booked for testing (scripts/acceptance/README.md).
`run --mock` needs no board: it plants on a new fake board and runs the real checker there.
boot and kmod are mock only, refused here and again by the board-side code (Q-PLANTS).

What makes the un-plant safe:
  * Every plant is a new entry with a random name, inert (README.md has the table). Nothing that
    exists is changed or replaced.
  * A "plant" line is on disk (fsync) in --log, a local 0600 file, BEFORE the plant is made. An
    "unplanted" line follows only when the board says the plant is gone. If the plant's own
    answer was lost, "it is not there" is not enough, because the plant could still arrive
    late: it stays open. A log with open plants blocks `run` and `hold` until `recover`.
  * The un-plant runs whatever happened (a lost answer, a wrong finding, Ctrl-C, SIGTERM, SIGHUP),
    with those signals ignored meanwhile, and is tried UNPLANT_TRIES times. It can be repeated,
    and removes only what is exactly as planted.
  * Nothing is planted unless the first check says tripwire:ok.

The check is production's: the PRODUCTION baseline of the hw_class from the controller, over
service.dputransport, with the checker that the last cleanup staged on the board. The
transport's own processes are in the `proc` class, so another way in would show differences.

It prints classes, counts and fixed codes only. The log also has the random plant names.
"""
import argparse
import json
import os
import re
import secrets
import signal
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone

from aba import (REPO, ToolError, add_board_gate, gate_message, read_private, run_tool, ssh_env)

CLASSES = ("identity", "sudo", "ssh", "sched", "boot", "bin", "kmod", "mount", "proc", "tmp",
           "daolab")
MOCK_ONLY = ("boot", "kmod")
REAL_CLASSES = tuple(c for c in CLASSES if c not in MOCK_ONLY)
NAME_RE = re.compile(r"daolab-plant-[0-9a-f]{16}")
ANSWER_RE = re.compile(r"planted|removed|absent|error:[a-z_]{1,32}")
CHECKER = os.path.join(REPO, "playbooks", "files", "daolab-tripwire.py")
CHECK_TIMEOUT = 300
AGENT_TIMEOUT = 90
UNPLANT_TRIES = 3
RETRY_SEC = 5

# Python 3.10 stdlib only. On the board it runs as root with the root "/" and "/proc":
#   python3 -I -B - plant|unplant <class> <name> <root> <proc>
# With any other root (the mock) it only writes there: a mount and a process become entries of
# the fake proc. It prints one word: planted, removed, absent or error:<code>.
AGENT = r'''
import os, re, shutil, signal, stat, subprocess, sys, time

MOCK_ONLY = ("boot", "kmod")
FILES = {"identity": ("etc/profile.d", ".txt", 0o644),
         "sudo": ("etc/sudoers.d", ".disabled", 0o440),
         "ssh": ("etc/ssh", "", 0o644),
         "sched": ("etc/cron.d", ".disabled", 0o644),
         "boot": ("etc/systemd/system", ".service", 0o644),
         "bin": ("usr/local/bin", "", 0o644),
         "kmod": ("etc/modprobe.d", ".conf", 0o644),
         "tmp": ("var/tmp", "", 0o644),
         "daolab": ("etc/daolab", "", 0o644)}
STATE = "var/lib/daolab"             # no tripwire class looks here
SLEEP_SEC = "21600"                  # the proc plant ends by itself
MOCK_PID = "9900001"


class Stop(Exception):
    pass


def real_dir(path):
    try:
        ok = stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        ok = False
    if not ok:
        raise Stop("no_dir")


def new_file(path, data, mode):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fchmod(fh.fileno(), mode)
        os.fsync(fh.fileno())


def remove_file(path, data):
    """Remove our file: regular, never through a link, and exactly our bytes (or a first part of
    them, when the plant was cut off)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return "absent"
    except OSError:
        raise Stop("not_ours")
    with os.fdopen(fd, "rb") as fh:
        ours = stat.S_ISREG(os.fstat(fh.fileno()).st_mode) and \
            data.startswith(fh.read(len(data) + 1))
    if not ours:
        raise Stop("not_ours")
    os.unlink(path)
    return "removed"


def mounted(path, proc):
    with open(os.path.join(proc, "self/mountinfo")) as fh:
        return any(line.split(" ")[4] == path for line in fh if len(line.split(" ")) > 4)


def command(*argv):
    p = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=30,
                       env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"})
    if p.returncode != 0:
        raise Stop("command_failed")


def remove_dir(path):
    try:
        os.rmdir(path)
    except FileNotFoundError:
        return "absent"
    except OSError:
        raise Stop("not_ours")
    return "removed"


def plant_mount(path, proc):
    os.mkdir(path, 0o700)
    command("mount", "-t", "tmpfs", "-o", "ro,size=4k,nosuid,nodev,noexec", "daolab-plant", path)


def unplant_mount(path, proc):
    for _ in range(3):
        if not mounted(path, proc):
            break
        command("umount", path)
    if mounted(path, proc):
        raise Stop("still_mounted")
    return remove_dir(path)


def pids_of(exe, proc):
    found = []
    for pid in os.listdir(proc):
        if not pid.isdigit():
            continue
        try:
            if os.readlink(os.path.join(proc, pid, "exe")) in (exe, exe + " (deleted)"):
                found.append(int(pid))
        except OSError:
            continue
    return found


def plant_proc(path, proc):
    exe = os.path.join(path, "sleep")
    os.mkdir(path, 0o700)
    shutil.copyfile("/usr/bin/sleep", exe)
    os.chmod(exe, 0o700)
    p = subprocess.Popen(["sleep", SLEEP_SEC], executable=exe, cwd="/", start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    time.sleep(0.5)
    if p.poll() is not None or not pids_of(exe, proc):
        raise Stop("not_running")


def unplant_proc(path, proc):
    exe = os.path.join(path, "sleep")
    for _ in range(50):
        pids = pids_of(exe, proc)
        if not pids:
            break
        for pid in pids:
            try:
                fd = os.pidfd_open(pid)
            except ProcessLookupError:
                continue
            try:
                if pid in pids_of(exe, proc):          # still ours, so the pidfd is ours
                    signal.pidfd_send_signal(fd, signal.SIGKILL)
            except ProcessLookupError:
                pass
            finally:
                os.close(fd)
        time.sleep(0.1)
    else:
        raise Stop("still_running")
    try:
        os.unlink(exe)
    except (FileNotFoundError, NotADirectoryError):
        pass
    return remove_dir(path)


def mock_mount(action, path, name, proc):
    info = os.path.join(proc, "self/mountinfo")
    line = "9901 1 0:99 / /%s/%s ro - tmpfs daolab-plant ro\n" % (STATE, name)
    with open(info) as fh:
        lines = fh.readlines()
    if action == "plant":
        if line in lines:
            raise FileExistsError
        new, answer = lines + [line], "planted"
    else:
        new, answer = [x for x in lines if x != line], "removed" if line in lines else "absent"
    with open(info, "w") as fh:
        fh.writelines(new)
    return answer


def mock_proc(action, path, name, proc):
    top = os.path.join(proc, MOCK_PID)
    exe, status = os.path.join(top, "exe"), os.path.join(top, "status")
    target = "/%s/%s/sleep" % (STATE, name)
    if action == "plant":
        os.mkdir(top)
        os.symlink(target, exe)
        new_file(status, b"Uid:\t0\t0\t0\t0\n", 0o444)
        return "planted"
    if not os.path.lexists(top):
        return "absent"
    if os.readlink(exe) != target:
        raise Stop("not_ours")
    os.unlink(status)
    os.unlink(exe)
    return remove_dir(top)


REAL = {"plant": {"mount": plant_mount, "proc": plant_proc},
        "unplant": {"mount": unplant_mount, "proc": unplant_proc}}
MOCK = {"mount": mock_mount, "proc": mock_proc}


def act(action, cls, name, root, proc):
    if cls in FILES:
        where, suffix, mode = FILES[cls]
        parent = os.path.join(root, where)
        real_dir(parent)
        path = os.path.join(parent, name + suffix)
        data = ("# daolab acceptance plant %s: safe to remove\n" % name).encode()
        if action == "unplant":
            return remove_file(path, data)
        new_file(path, data, mode)
        return "planted"
    path = os.path.join(root, STATE, name)
    if root != "/":
        return MOCK[cls](action, path, name, proc)
    real_dir("/" + STATE)
    return REAL[action][cls](path, proc) or "planted"


def run(argv):
    try:
        action, cls, name, root, proc = argv
    except ValueError:
        return "error:bad_args"
    if action not in ("plant", "unplant") or (cls not in FILES and cls not in MOCK) or \
            not re.fullmatch(r"daolab-plant-[0-9a-f]{16}", name) or \
            (root == "/") != (proc == "/proc"):
        return "error:bad_args"
    if root == "/" and cls in MOCK_ONLY:
        return "error:mock_only"
    try:
        return act(action, cls, name, root, proc)
    except Stop as e:
        return "error:" + str(e)
    except FileExistsError:
        return "error:exists"
    except Exception:
        return "error:failed"


if __name__ == "__main__":
    print(run(sys.argv[1:]))
'''


# ---- the log ------------------------------------------------------------------------------------

class Refused(ToolError):
    """The board answered with an error, so that action is over there."""


def new_name():
    return f"daolab-plant-{secrets.token_hex(8)}"


class PlantLog:
    """JSON lines {"at", "event", "class", "name"}, mode 0600, each fsynced before add() returns.
    The events are plant, answered (the board answered that plant) and unplanted."""

    def __init__(self, path):
        self.path = os.path.abspath(path)
        new = not os.path.lexists(self.path)
        try:
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW
                         | os.O_CLOEXEC, 0o600)
            os.close(fd)
            if new:
                d = os.open(os.path.dirname(self.path), os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(d)
                finally:
                    os.close(d)
        except OSError:
            raise ToolError("--log: can't be opened") from None
        self._lines()                                  # its owner and mode, before any plant

    def _lines(self):
        return read_private(self.path, "plant log", 16 << 20).split(b"\n")

    def add(self, event, cls, name):
        doc = {"at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
               "event": event, "class": cls, "name": name}
        torn = self._lines()[-1] != b""                # end a line that a crash cut off
        data = (b"\n" if torn else b"") + json.dumps(doc).encode() + b"\n"
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            if os.write(fd, data) != len(data):
                raise ToolError("plant log: a write was cut short")
            os.fsync(fd)
        finally:
            os.close(fd)

    def open_plants(self):
        """[(class, name)] planted and not yet un-planted, in order. A line that does not parse
        is a cut-off add(). Such an add() never returned, so a "plant" was never made; an
        "unplanted" only means that one plant is un-planted again, which changes nothing."""
        found = []
        for event, item in self._entries():
            if event == "plant" and item not in found:
                found.append(item)
            elif event == "unplanted" and item in found:
                found.remove(item)
        return found

    def answered(self, cls, name):
        return ("answered", (cls, name)) in self._entries()

    def _entries(self):
        entries = []
        for line in self._lines():
            try:
                doc = json.loads(line)
                event, item = doc["event"], (doc["class"], doc["name"])
            except (ValueError, KeyError, TypeError):
                continue
            if item[0] not in CLASSES or not isinstance(item[1], str) \
                    or not NAME_RE.fullmatch(item[1]):
                raise ToolError("plant log: an entry is not valid; check it by hand")
            entries.append((event, item))
        return entries


# ---- the matrix ---------------------------------------------------------------------------------

SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


@contextmanager
def signals_ignored():
    old = {s: signal.signal(s, signal.SIG_IGN) for s in SIGNALS}
    try:
        yield
    finally:
        for s, handler in old.items():
            signal.signal(s, handler)


def _interrupt(signum, frame):
    raise KeyboardInterrupt


def plant(board, log, cls, name):
    log.add("plant", cls, name)                        # on disk before the board is touched
    try:
        answer = board.agent("plant", cls, name)
    except Refused:
        log.add("answered", cls, name)
        raise
    log.add("answered", cls, name)
    if answer != "planted":
        raise ToolError(f"{cls}: bad answer to the plant")


def unplant(board, log, cls, name, recovering=False):
    with signals_ignored():
        for n in range(UNPLANT_TRIES):
            try:
                answer = board.agent("unplant", cls, name)
                if answer == "removed" or (answer == "absent" and
                                           (recovering or log.answered(cls, name))):
                    log.add("unplanted", cls, name)
                    return
                why = "not there, but the plant's answer was lost: it may still arrive"
            except ToolError as e:
                why = str(e)
            if n + 1 < UNPLANT_TRIES:
                time.sleep(RETRY_SEC)
    raise ToolError(f"{cls}: NOT SURELY REMOVED ({why}). Wait {AGENT_TIMEOUT} s, then run "
                    "`recover` with the same --log")


def unplant_all(board, log, say=None, recovering=False):
    """Try every open plant, even after one fails."""
    failed = []
    for cls, name in log.open_plants():
        try:
            unplant(board, log, cls, name, recovering)
            if say:
                say(f"{cls}: removed")
        except ToolError as e:
            failed.append(str(e))
    if failed:
        raise ToolError("; ".join(failed))


def items_text(items):
    return " ".join(items) or "tripwire:ok"


def need_baseline(board, when):
    items = board.check()
    if items:
        raise ToolError(f"the board is not at its baseline {when}: {items_text(items)}")


def start(board, log):
    if log.open_plants():
        raise ToolError("the log has open plants: run `recover` with it first")
    need_baseline(board, "before any plant")


def run_matrix(board, log, classes, say):
    start(board, log)
    for cls in classes:
        name = new_name()
        try:
            plant(board, log, cls, name)
            found = board.check()
        finally:
            if (cls, name) in log.open_plants():
                unplant(board, log, cls, name)
        if found != [f"tripwire:{cls}:1"]:
            raise ToolError(f"{cls}: expected tripwire:{cls}:1, found {items_text(found)}")
        need_baseline(board, f"after the {cls} un-plant")
        say(f"{cls}: found {found[0]}, removed, tripwire:ok")


def hold(board, log, classes, say):
    start(board, log)
    try:
        for cls in classes:
            plant(board, log, cls, new_name())
        found = board.check()
        expected = [f"tripwire:{c}:1" for c in CLASSES if c in classes]
        if found != expected:
            raise ToolError(f"expected {items_text(expected)}, found {items_text(found)}")
    except BaseException:
        unplant_all(board, log)
        raise
    say(f"held: {items_text(found)}")
    say("the plants STAY on the board: book a slot and end it (within 6 h), then run `recover` "
        "with the same --log")


def recover(board, log, say):
    unplant_all(board, log, say, recovering=True)
    need_baseline(board, "after the un-plant")
    say("no open plants; tripwire:ok")


# ---- the boards ---------------------------------------------------------------------------------

def agent_answer(p):
    text = (p.stdout or b"").decode("ascii", "replace").strip()
    if p.returncode != 0 or not ANSWER_RE.fullmatch(text):
        raise ToolError("board: no valid answer") from None
    if text.startswith("error:"):
        raise Refused(f"board: {text[6:]}")
    return text


def run_agent(run, argv):
    """In its own session, so a Ctrl-C in the terminal can't stop an un-plant half way."""
    try:
        p = run(argv, input=AGENT.encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=AGENT_TIMEOUT, env=ssh_env(), start_new_session=True)
    except (OSError, subprocess.TimeoutExpired):
        raise ToolError("board: no connection, or it timed out") from None
    return agent_answer(p)


def _service():
    if REPO not in sys.path:
        sys.path.insert(0, REPO)
    from service import dputransport, runner, tripwire
    return dputransport, runner, tripwire


class RealBoard:
    def __init__(self, transport, baseline, run=None):
        self.transport, self.baseline = transport, baseline
        self._run = run or subprocess.run

    def agent(self, action, cls, name):
        t = self.transport
        return run_agent(self._run, [
            "ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o",
            f"UserKnownHostsFile={t.known_hosts}", "-l", t.user, t.host,
            "sudo", "-n", "/usr/bin/python3", "-I", "-B", "-", action, cls, name, "/", "/proc"])

    def check(self):
        dputransport, runner, tripwire = _service()
        try:
            return tripwire.check_items(*self.transport.run_root_text(
                runner.DPU_TRIPWIRE_SCRIPT, ["--mode", "check"], stdin=self.baseline,
                timeout=CHECK_TIMEOUT))
        except (dputransport.TransportError, tripwire.TripwireError) as e:
            raise ToolError(f"tripwire check: could not verify ({e.code})") from None


def read_baseline(directory, hw_class):
    tripwire = _service()[2]
    try:
        return tripwire.read_baseline(directory, hw_class)
    except tripwire.TripwireError as e:
        raise ToolError(f"baseline: {e.code}") from None


def real_board(a):
    base = read_baseline(a.tripwire_dir, a.hw_class)
    if base is None or base.kind != "production":
        raise ToolError("no production baseline for this hw_class in --tripwire-dir")
    dputransport = _service()[0]
    try:
        t = dputransport.SshTransport.from_inventory(os.path.abspath(a.inventory), a.dpu,
                                                     a.known_hosts)
    except dputransport.TransportError as e:
        raise ToolError(f"the board's ssh: {e.code}") from None
    return RealBoard(t, base.data)


MOCK_FILES = {"etc/passwd": "root:x:0:0:root:/root:/bin/bash\n",
              "etc/sudoers": "root ALL=(ALL:ALL) ALL\n", "etc/ssh/sshd_config": "# mock\n",
              "etc/crontab": "# mock\n"}
MOCK_DIRS = ("etc/profile.d", "etc/sudoers.d", "etc/cron.d", "etc/systemd/system",
             "etc/modprobe.d", "etc/daolab", "usr/local/bin", "var/tmp", "var/lib/daolab")


def make_mock_board(base):
    """A small fake board under the new directory `base`; its path."""
    os.mkdir(base, 0o700)
    for rel in MOCK_DIRS:
        os.makedirs(os.path.join(base, "root", rel))
    os.makedirs(os.path.join(base, "proc", "self"))
    files = {os.path.join("root", rel): text for rel, text in MOCK_FILES.items()}
    files["proc/modules"] = "nfs 16384 0 - Live 0x0\n"
    files["proc/self/mountinfo"] = "1 0 8:1 / / rw - ext4 /dev/root rw\n"
    for rel, text in files.items():
        path = os.path.join(base, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "x") as fh:
            fh.write(text)
    return base


class MockBoard:
    """The same board-side code and the real checker, on a fake board (stdlib only)."""

    def __init__(self, base):
        self.root, self.proc = os.path.join(base, "root"), os.path.join(base, "proc")
        doc = {"format": "daolab-tripwire-collect/1", "ignore": {}}
        collected = json.loads(self._checker("collect", doc))["classes"]
        self.baseline = {"format": "daolab-tripwire/1", "version": 1, "hw_class": "mock",
                         "classes": {c: {"fingerprints": collected[c]["fingerprints"],
                                         "ignore": []} for c in CLASSES}}

    def _checker(self, mode, doc):
        p = subprocess.run([sys.executable, "-I", "-B", CHECKER, "--mode", mode, "--root",
                            self.root, "--proc", self.proc], input=json.dumps(doc).encode(),
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           timeout=CHECK_TIMEOUT)
        if p.returncode != 0:
            raise ToolError("mock: the checker failed")
        return p.stdout.decode("ascii")

    def agent(self, action, cls, name):
        return run_agent(subprocess.run, [sys.executable, "-I", "-B", "-", action, cls, name,
                                          self.root, self.proc])

    def check(self):
        lines = self._checker("check", self.baseline).splitlines()
        return [] if lines == ["tripwire:ok"] else lines


# ---- the command line -----------------------------------------------------------------------------

def parser():
    p = argparse.ArgumentParser(description="The tripwire plant matrix (see README.md).")
    p.add_argument("action", choices=("run", "hold", "recover"))
    add_board_gate(p)
    p.add_argument("--log", required=True, help="the local plant log; keep it for `recover`")
    p.add_argument("--class", dest="classes", action="append", choices=CLASSES,
                   help="only this class (can be repeated); default: every allowed class")
    p.add_argument("--mock", action="store_true", help="`run` on a new fake board")
    p.add_argument("--mock-dir", help="where the fake board goes (default: a new temp dir)")
    p.add_argument("--hw-class", default="sdp-pf1-vf8")
    p.add_argument("--tripwire-dir", default="/etc/daolab/tripwire")
    p.add_argument("--inventory", default=os.path.join(REPO, "inventory", "hosts.yml"))
    p.add_argument("--dpu", default="dpu-01")
    p.add_argument("--known-hosts", default="~/.ssh/known_hosts")
    return p


def run_mock(a, classes):
    with tempfile.TemporaryDirectory(prefix="daolab-plants-", dir=a.mock_dir) as d:
        board = MockBoard(make_mock_board(os.path.join(d, "board")))
        run_matrix(board, PlantLog(a.log), classes, print)


def main(argv=None):
    a = parser().parse_args(argv)
    if a.mock and a.action != "run":
        print("refused: --mock is only for `run`")
        return 2
    refused = None if a.mock else gate_message(a.booked)
    chosen = a.classes or (CLASSES if a.mock else REAL_CLASSES)
    classes = tuple(c for c in CLASSES if c in chosen)
    if not refused and not a.mock and set(classes) & set(MOCK_ONLY):
        refused = "refused: boot and kmod are mock only (Q-PLANTS)"
    if refused:
        print(refused)
        return 2

    def work():
        if a.mock:
            return run_mock(a, classes)
        board, log = real_board(a), PlantLog(a.log)
        if a.action == "recover":
            return recover(board, log, print)
        return (run_matrix if a.action == "run" else hold)(board, log, classes, print)

    old = {s: signal.signal(s, _interrupt) for s in (signal.SIGTERM, signal.SIGHUP)}
    try:
        rc = run_tool(work)
    finally:
        for s, handler in old.items():
            signal.signal(s, handler)
    if rc and not a.mock:
        print("if a plant was made, run `recover` with the same --log before anything else")
    return rc


if __name__ == "__main__":
    sys.exit(main())
