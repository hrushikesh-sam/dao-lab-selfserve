"""B-112b-1: cleanup leaves the board as it was before the booking, for what the tripwire sees.

A deploy leaves five things a strict tripwire baseline would report after cleanup: the otel
agent's config (it names the reservation and its user), the app exporter's systemd unit (deploy
rewrites it per use case; bringup never installs it), the SmartNIC launch log and PCI read-back
in /tmp, and the ml-tvm smoke binary. Cleanup now removes them (reconcile too, for the otel
config), and each removal is harmless when the item is not there.

The real playbooks run through the Lab harness (tests/test_playbooks.py) against a fake board
root, tmp_path/board, that every path variable points into. The tripwire checker itself
(playbooks/files/daolab-tripwire.py --mode collect --root) then walks that tree, so the classes
that see these items (boot, bin, tmp, daolab) are compared before the booking and after
cleanup. FAKELAB_SYSTEMD_DIR (tests/fakelab.py) gives unit files and their enable links real
paths on the board, as systemctl enable/disable leave them. The SmartNIC runbook playbooks are
stand-ins that write the two /tmp files under the board, where the real roles write /tmp.
Nothing here uses sudo (ansible_become is off) or touches the test machine's /etc, /tmp, /usr
or /var. Failures report counts, item names and booleans only.
"""
import json
import os
import shutil
import stat
import subprocess
import sys

import pytest
import yaml

from tests.test_ml_tvm import ML_ROLES, ML_VERIFY_MATCH, MlBoard
from tests.test_playbooks import ANSIBLE, REPO, REST_NGINX, api, board, books, lab  # noqa: F401

pytestmark = pytest.mark.skipif(not ANSIBLE, reason="ansible-playbook not installed")

CHECKER = os.path.join(REPO, "playbooks", "files", "daolab-tripwire.py")
EXPORTER = os.path.join(REPO, "playbooks", "files", "daolab-app-exporter")
CLASSES = ("boot", "bin", "tmp", "daolab")
UNIT = "daolab-app-exporter.service"
# daolab-otel.service: constant bytes (bin path + config path), enabled by deploy and disabled
# by cleanup, so steady from the first booking on and out of this task's scope. Ignored only
# when a never-booked board is compared with the same board after a cleanup; steady-state
# comparisons (one cleanup against the next) ignore nothing.
FIRST_BOOKING = {"boot": ["etc/systemd/system/daolab-otel.service"]}
APPS = {"none": ("vpp", {}),
        "dao-smartnic": ("smartnic", {"snapp": {"on": "dpu", "app": "dao-smartnic"}}),
        "dao-vpp": ("vpp", {"vpp": {"on": "dpu", "app": "dao-vpp"}}),
        "nginx-tls": ("tls-proxy-nginx", {"proxy": {"on": "dpu", "app": "nginx-tls"}}),
        "ml-tvm": ("ml-tvm", ML_ROLES)}
USERS = ("alice", "bob")


class Board:
    """A DPU's filesystem under tmp_path/board, as it is before a booking: the bringup marker,
    the resting nginx-tls unit with its enable link, and the binaries an earlier booking
    installed (otelcol-contrib, the exporter). No otel config, no exporter unit."""

    def __init__(self, lab, books, monkeypatch):
        self.lab, self.books = lab, books
        self.root = lab.dir / "board"
        self.units = self.root / "etc" / "systemd" / "system"
        self.wants = self.units / "multi-user.target.wants"
        self.bin = self.root / "usr" / "local" / "bin"
        self.otel = self.root / "etc" / "daolab" / "otelcol.yaml"
        self.unit = self.units / UNIT
        self.link = self.wants / UNIT
        self.smoke = self.bin / "daolab-ml-smoke"
        self.snic_log = self.root / "tmp" / "dao-smart-nic-ansible.log"
        self.pci_after = self.root / "tmp" / "pci-after.txt"
        self.proc = lab.dir / "board-proc"
        for d in (self.root / "etc" / "daolab", self.wants, self.bin, self.root / "tmp",
                  self.proc):
            d.mkdir(parents=True, exist_ok=True)
        # the board's modes (made by root, umask 022), not this machine's umask: deploy's otel
        # role sets etc/daolab to 0755 (roles/otel_agent/tasks/main.yml), as bringup leaves it
        for d in (self.root / "etc" / "daolab", self.wants, self.units, self.bin):
            d.chmod(0o755)
        (self.root / "tmp").chmod(0o1777)
        (self.root / "etc" / "daolab" / "hw_class").write_text("sdp-pf1-vf8\n")
        (self.units / "nginx-tls.service").write_text("[Service]\nExecStart=/opt/nginx\n")
        (self.wants / "nginx-tls.service").symlink_to(self.units / "nginx-tls.service")
        otelcol = self.bin / "otelcol-contrib"
        otelcol.write_text("#!/bin/sh\n")
        otelcol.chmod(0o755)
        shutil.copyfile(EXPORTER, self.bin / "daolab-app-exporter")
        (self.bin / "daolab-app-exporter").chmod(0o755)
        (lab.dir / "async_nginx.conf").write_text(REST_NGINX)
        self.snic_books = lab.dir / "snic-books"
        self.snic_books.mkdir()
        effect = {"01_build": "true",
                  "02_launch_verify": "fakeproc start dao-smart-nic && "
                                      f"echo launched > {self.snic_log}",
                  "03_cleanup": "fakeproc stop dao-smart-nic && "
                                f"echo '0002:03:00.0 drv=rvu_nicpf' > {self.pci_after}"}
        for name, cmd in effect.items():
            (self.snic_books / f"{name}.yml").write_text(yaml.safe_dump([{
                "hosts": "dpu", "gather_facts": False, "tasks": [
                    {"ansible.builtin.shell": cmd, "changed_when": False}]}]))
        monkeypatch.setenv("FAKELAB_SYSTEMD_DIR", str(self.units))

    def vars(self, **over):
        return {**self.books.vars, "daolab_smartnic_books": str(self.snic_books),
                "app_exporter_bin": str(self.bin / "daolab-app-exporter"),
                "app_exporter_unit_dir": str(self.units),
                "otel_agent_bin": str(self.bin / "otelcol-contrib"),
                "otel_agent_config": str(self.otel), "otel_agent_unit_dir": str(self.units),
                "otel_agent_home": str(self.lab.dir / "otel-home"),
                "ml_smoke_bin": str(self.smoke), "daolab_dpu_root": str(self.root),
                "nginx_tls_conf": str(self.lab.dir / "async_nginx.conf"),
                "nginx_tls_manage_crypto": False, "nginx_tls_check": False,
                "ansible_become": False,
                "ansible_remote_tmp": str(self.lab.dir / "ansible-remote-tmp"), **over}

    def items(self):
        """Each item: None when absent, else (type, mode, uid, bytes or link target)."""
        out = {}
        for name in ("otel", "unit", "link", "smoke", "snic_log", "pci_after"):
            p = getattr(self, name)
            try:
                st = os.lstat(p)
            except FileNotFoundError:
                out[name] = None
                continue
            body = p.read_bytes() if stat.S_ISREG(st.st_mode) else os.readlink(p)
            out[name] = (stat.S_IFMT(st.st_mode), stat.S_IMODE(st.st_mode), st.st_uid, body)
        return out

    def changed(self, before):
        """The names of the items not as they were (never their contents)."""
        now = self.items()
        return sorted(k for k in now if now[k] != before[k])

    def present(self):
        return sorted(k for k, v in self.items().items() if v is not None)

    def collect(self, ignore=None):
        """The checker's own collect over the board: {class: set of fingerprints}."""
        doc = json.dumps({"format": "daolab-tripwire-collect/1", "ignore": ignore or {}})
        p = subprocess.run([sys.executable, "-I", CHECKER, "--mode", "collect",
                            "--root", str(self.root), "--proc", str(self.proc)],
                           input=doc.encode(), capture_output=True, timeout=120)
        assert p.returncode == 0, p.stdout[:40]
        classes = json.loads(p.stdout)["classes"]
        return {c: set(classes[c]["fingerprints"]) for c in CLASSES}

    def names_left(self, names):
        """How many board files hold one of these user names (a count, never a path)."""
        hits = 0
        for dirpath, _, files in os.walk(self.root):
            for f in files:
                p = os.path.join(dirpath, f)
                if os.path.isfile(p) and not os.path.islink(p):
                    with open(p, "rb") as fh:
                        data = fh.read()
                    hits += any(n.encode() in data for n in names)
        return hits


def differ(a, b):
    """Per class, how many fingerprints differ ({} = the same board)."""
    return {c: len(a[c] ^ b[c]) for c in CLASSES if a[c] != b[c]}


@pytest.fixture
def dpu(lab, books, monkeypatch):
    board(lab, installed=["vpp"])                  # nginx-tls.service, the resting state
    return Board(lab, books, monkeypatch)


@pytest.fixture
def ml(lab):
    b = MlBoard(lab)
    yield b
    b.stop()


def ml_vars(dpu, ml):
    """The fake ML board's paths, with the smoke binary on the board."""
    verify = {"from": "infer", "cmd": f"set -a; . {ml.env_file}; set +a; {dpu.smoke}",
              **ML_VERIFY_MATCH}
    return {**ml.vars, "ml_smoke_bin": str(dpu.smoke), "daolab_verify": verify}


def deploy(lab, api, dpu, rid, user, app, **over):
    """deploy.yml with VMs off and a collector: the app, the owner's access, the otel agent."""
    usecase, roles = APPS[app]
    ev = {"reservation_id": rid, "user": user, "usecase": usecase, "daolab_roles": roles,
          "daolab_app": app, "daolab_deploy_vms": False, "hw_class": "", "daolab_vms": [],
          "daolab_verify": {}, "daolab_api_url": api["url"], "daolab_internal_secret": "s3",
          "daolab_otel_collector": "otel.lab:4317", "allow_destructive_changes": True,
          "allow_launch": True, "allow_cleanup": True, "daolab_no_log": False}
    ev.update(dpu.vars(**over))
    return lab.run("deploy.yml", **ev)


def cleanup(lab, dpu, rid, user, app, playbook="cleanup.yml", **over):
    usecase, roles = APPS[app]
    ev = {"reservation_id": rid, "user": user, "usecase": usecase, "daolab_roles": roles,
          "daolab_app": app, "daolab_deploy_vms": False, "allow_destructive_changes": True,
          "allow_cleanup": True}
    ev.update(dpu.vars(**over))
    return lab.run(playbook, **ev)


# ---- SmartNIC: two reservations, deploy then cleanup -----------------------------------------

def test_smartnic_cleanup_puts_back_what_the_booking_left(lab, api, dpu):
    pristine, before = dpu.items(), dpu.collect(FIRST_BOOKING)
    assert dpu.present() == []
    steady = []
    for rid, user in zip((12, 13), USERS):
        assert deploy(lab, api, dpu, rid, user, "dao-smartnic") == 0, lab.stdout[-3000:]
        # the booking made every item, and the checker sees them
        assert dpu.present() == ["link", "otel", "snic_log", "unit"]
        assert user.encode() in dpu.otel.read_bytes()
        assert lab.state()["units"][UNIT] == "active"
        assert set(differ(before, dpu.collect(FIRST_BOOKING))) == {"boot", "tmp", "daolab"}
        assert cleanup(lab, dpu, rid, user, "dao-smartnic") == 0, lab.stdout[-3000:]
        # (a) every item back to its state before the booking: absent, as bringup leaves it
        assert dpu.changed(pristine) == []
        assert UNIT not in lab.state()["units"]           # stopped, disabled and forgotten
        assert dpu.names_left(USERS) == 0                 # no user name left on the board
        # (c) the checker sees the board exactly as before the booking
        assert differ(before, dpu.collect(FIRST_BOOKING)) == {}
        steady.append(dpu.collect())
    # (b) two reservations with different users and ids: the same board, nothing ignored
    assert differ(steady[0], steady[1]) == {}
    # cleanup again is harmless
    assert cleanup(lab, dpu, 13, "bob", "dao-smartnic") == 0, lab.stdout[-3000:]
    assert dpu.changed(pristine) == [] and differ(steady[1], dpu.collect()) == {}


# ---- ml-tvm ----------------------------------------------------------------------------------

def test_ml_tvm_cleanup_removes_the_smoke_binary_and_the_exporter_unit(lab, api, dpu, ml):
    ml.on("vfio-pci")
    pristine, before = dpu.items(), dpu.collect(FIRST_BOOKING)
    assert deploy(lab, api, dpu, 14, "alice", "ml-tvm", **ml_vars(dpu, ml)) == 0, \
        lab.stdout[-3000:]
    assert dpu.present() == ["link", "otel", "smoke", "unit"]
    assert "--app ml" in dpu.unit.read_text()
    assert cleanup(lab, dpu, 14, "alice", "ml-tvm", **ml_vars(dpu, ml)) == 0, lab.stdout[-3000:]
    assert dpu.changed(pristine) == [] and UNIT not in lab.state()["units"]
    assert differ(before, dpu.collect(FIRST_BOOKING)) == {}
    after = dpu.collect()
    assert cleanup(lab, dpu, 14, "alice", "ml-tvm", **ml_vars(dpu, ml)) == 0, lab.stdout[-3000:]
    assert dpu.changed(pristine) == [] and differ(after, dpu.collect()) == {}


# ---- the other two apps that install the exporter ------------------------------------------

@pytest.mark.parametrize("app,arg", [("dao-vpp", "--app vpp"), ("nginx-tls", "--app nginx")])
def test_vpp_and_tls_cleanup_remove_the_exporter_unit(lab, api, dpu, app, arg):
    pristine, before = dpu.items(), dpu.collect(FIRST_BOOKING)
    assert deploy(lab, api, dpu, 12, "alice", app) == 0, lab.stdout[-3000:]
    assert arg in dpu.unit.read_text() and dpu.link.is_symlink()
    assert cleanup(lab, dpu, 12, "alice", app) == 0, lab.stdout[-3000:]
    assert dpu.changed(pristine) == [] and UNIT not in lab.state()["units"]
    assert differ(before, dpu.collect(FIRST_BOOKING)) == {}


# ---- reconcile (force-clean): the previous user's name does not stay -----------------------

def test_reconcile_removes_the_otel_config_and_what_the_app_left(lab, api, dpu):
    """A booking whose cleanup never ran, reconciled twice. Nothing is ignored here, so boot is
    not compared (the steady daolab-otel.service unit file is new); every other class is. Boot on
    this path: test_the_otel_agent_is_stopped_and_disabled."""
    pristine, before = dpu.items(), dpu.collect()
    assert deploy(lab, api, dpu, 12, "alice", "dao-smartnic") == 0, lab.stdout[-3000:]
    assert dpu.names_left(USERS) == 1                    # the otel config names alice
    for _ in range(2):                                   # twice: harmless
        assert cleanup(lab, dpu, 12, "alice", "dao-smartnic", playbook="reconcile.yml") == 0, \
            lab.stdout[-3000:]
        assert dpu.changed(pristine) == [] and dpu.names_left(USERS) == 0
        assert {c: n for c, n in differ(before, dpu.collect()).items() if c != "boot"} == {}


# ---- nothing was created: cleanup passes and creates nothing ---------------------------------

@pytest.mark.parametrize("app", list(APPS))
def test_a_cleanup_where_the_booking_made_nothing_passes_and_adds_nothing(lab, dpu, ml, app):
    ml.on("")                                            # ML device unbound: nothing to give back
    over = ml_vars(dpu, ml) if app == "ml-tvm" else {}
    pristine, before = dpu.items(), dpu.collect()
    for _ in range(2):
        assert cleanup(lab, dpu, 12, "alice", app, **over) == 0, lab.stdout[-3000:]
        assert dpu.changed(pristine) == [] and differ(before, dpu.collect()) == {}
    assert not dpu.otel.exists()                         # absent stays absent


# ---- the user was root ----------------------------------------------------------------------

def test_a_link_planted_at_the_otel_config_path_goes_and_its_target_stays(lab, dpu):
    precious = lab.dir / "precious"
    precious.write_text("keep\n")
    dpu.otel.symlink_to(precious)
    assert cleanup(lab, dpu, 12, "alice", "none") == 0, lab.stdout[-3000:]
    assert not os.path.lexists(dpu.otel) and precious.read_text() == "keep\n"


def test_an_enable_link_left_without_its_unit_file_goes_too(lab, dpu):
    """The unit file was deleted during the booking, so `systemctl disable` cannot remove the
    link (it reads the file's [Install]); cleanup removes the link by its path."""
    dpu.link.symlink_to(dpu.unit)                        # dangling
    assert cleanup(lab, dpu, 12, "alice", "dao-smartnic") == 0, lab.stdout[-3000:]
    assert not os.path.lexists(dpu.link)


# ---- B-112b-2: the otel agent is off, and a failure to turn it off shows ----------------------

OTEL_UNIT = "daolab-otel.service"
SYSTEMCTL = """#!/bin/sh
# the fake systemctl, except that one verb answers rc {rc} for the otel agent
if [ "$1" = "{verb}" ]; then
  case "$*" in *daolab-otel*) echo "{noise}" >&2; exit {rc};; esac
fi
exec "{fakelab}" "$@"
"""


def break_systemctl(lab, verb, rc):
    """One systemctl verb answers `rc` for the otel agent; everything else is the fake's."""
    real = lab.bindir / "real"
    real.mkdir(exist_ok=True)
    if not (real / "systemctl").exists():
        (real / "systemctl").symlink_to(lab.bindir / "fakelab")
        (lab.bindir / "systemctl").unlink()
    shim = lab.bindir / "systemctl"
    shim.write_text(SYSTEMCTL.format(verb=verb, rc=rc, noise="zq7noise",
                                     fakelab=real / "systemctl"))
    shim.chmod(0o755)


@pytest.mark.parametrize("playbook", ["cleanup.yml", "reconcile.yml"])
def test_the_otel_agent_is_stopped_and_disabled(lab, api, dpu, playbook):
    """Boot included: with the enable link gone, only the steady unit file is new."""
    before = dpu.collect(FIRST_BOOKING)
    assert deploy(lab, api, dpu, 12, "alice", "dao-smartnic") == 0, lab.stdout[-3000:]
    otel_link = dpu.wants / OTEL_UNIT
    assert lab.state()["units"][OTEL_UNIT] == "active" and otel_link.is_symlink()
    for _ in range(2):                                   # twice: harmless
        assert cleanup(lab, dpu, 12, "alice", "dao-smartnic", playbook=playbook) == 0, \
            lab.stdout[-3000:]
        assert lab.state()["units"][OTEL_UNIT] == "inactive"
        assert not os.path.lexists(otel_link) and not dpu.otel.exists()
        assert differ(before, dpu.collect(FIRST_BOOKING)) == {}


@pytest.mark.parametrize("playbook", ["cleanup.yml", "reconcile.yml"])
@pytest.mark.parametrize("verb", ["stop", "disable"])
def test_a_failed_stop_or_disable_shows_after_everything_else_ran(lab, api, dpu, playbook, verb):
    assert deploy(lab, api, dpu, 12, "alice", "dao-smartnic") == 0, lab.stdout[-3000:]
    break_systemctl(lab, verb, 1)
    assert cleanup(lab, dpu, 12, "alice", "dao-smartnic", playbook=playbook) != 0
    assert f"otel agent: {verb} failed" in lab.stdout
    assert "zq7noise" not in lab.stdout                  # fixed text only
    assert dpu.present() == []                           # config, app files: all cleaned
    assert "dao-smart-nic" not in lab.state().get("procs", [])


@pytest.mark.parametrize("playbook", ["cleanup.yml", "reconcile.yml"])
def test_a_missing_otel_unit_is_fine(lab, dpu, playbook):
    """The return code systemctl gives for `stop` on a unit that is not loaded."""
    break_systemctl(lab, "stop", 5)
    assert cleanup(lab, dpu, 12, "alice", "none", playbook=playbook) == 0, lab.stdout[-3000:]
    assert not [c for c in lab.calls("systemctl") if c[1:2] == ["disable"]
                and any("daolab-otel" in a for a in c)]


# ---- B-112b-2: stale restore ciphertext (B-110's follow-up) -----------------------------------

def restore_dir(dpu):
    d = dpu.root / "var" / "lib" / "daolab" / "restore"
    d.mkdir(parents=True)
    d.chmod(0o700)
    return d


def test_cleanup_removes_stale_restore_ciphertext_only(lab, dpu):
    d = restore_dir(dpu)
    canary = "AGE-SECRET-" + "KEY-1" + "Q" * 58           # S-shaped, built at run time
    names = ["0" * 32 + ".age", ".hidden.age", "zq7name.age"]
    for n in names:
        (d / n).write_text(canary)
    precious = lab.dir / "precious.age"
    precious.write_text("keep\n")
    (d / "link.age").symlink_to(precious)
    (d / "daolab-restore.py").write_text("script\n")
    (d / "dir.age").mkdir()
    (d / "dir.age" / "inner.age").write_text("keep\n")
    capture = d.parent / "capture"
    capture.mkdir()
    (capture / "kept.age").write_text("keep\n")
    for _ in range(2):
        assert cleanup(lab, dpu, 12, "alice", "none") == 0, lab.stdout[-3000:]
        assert sorted(os.listdir(d)) == ["daolab-restore.py", "dir.age"]
        assert canary not in lab.stdout and "zq7name" not in lab.stdout
    assert precious.read_text() == "keep\n" and (d / "dir.age" / "inner.age").exists()
    assert (capture / "kept.age").exists()


def test_a_link_planted_at_the_restore_dir_is_not_followed(lab, dpu):
    other = lab.dir / "other"
    other.mkdir()
    (other / "x.age").write_text("keep\n")
    parent = dpu.root / "var" / "lib" / "daolab"
    parent.mkdir(parents=True)
    (parent / "restore").symlink_to(other)
    assert cleanup(lab, dpu, 12, "alice", "none") == 0, lab.stdout[-3000:]
    assert (other / "x.age").exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root can delete from a read-only directory")
def test_ciphertext_that_cannot_be_removed_shows_after_everything_else_ran(lab, api, dpu):
    assert deploy(lab, api, dpu, 12, "alice", "dao-smartnic") == 0, lab.stdout[-3000:]
    d = restore_dir(dpu)
    (d / "zq7name.age").write_text("x")
    d.chmod(0o500)
    try:
        assert cleanup(lab, dpu, 12, "alice", "dao-smartnic") != 0
    finally:
        d.chmod(0o700)
    assert "restore ciphertext: removal failed" in lab.stdout and "zq7name" not in lab.stdout
    assert dpu.present() == []
