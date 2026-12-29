"""The real playbooks, run by real ansible-playbook against a fake testbed (tests/fakelab.py).

tb-01-xcp and dpu-01 are local connections; `xe`, `xl`, `pgrep`, `systemctl`, `ping`, ... are
the fakelab script, answering from a JSON state file. That exercises each playbook's logic
(which commands, in which order, what it reports, idempotency) without hardware; the commands'
real output formats are only checked on the testbed (B-85/B-86).

Skipped unless ansible-playbook is available: `pip install -e .[ansible]`, or point
DAOLAB_TEST_ANSIBLE_PLAYBOOK at one.
"""
import json
import time
from pathlib import Path
import os
import shutil
import stat
import subprocess
import sys
import uuid

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_VENV_ANSIBLE = os.path.join(os.path.dirname(sys.executable), "ansible-playbook")
ANSIBLE = (os.environ.get("DAOLAB_TEST_ANSIBLE_PLAYBOOK") or shutil.which("ansible-playbook")
           or (_VENV_ANSIBLE if os.path.exists(_VENV_ANSIBLE) else None))
pytestmark = pytest.mark.skipif(not ANSIBLE, reason="ansible-playbook not installed "
                                                    "(pip install -e .[ansible])")

FAKES = ("daolab-xo", "xe", "xl", "pgrep", "pkill", "loginctl", "systemctl", "ping", "arping",
         "pktgen", "h2load", "which", "vppctl", "dpdk-devbind.py", "fakeproc", "getent",
         "useradd", "usermod", "chpasswd", "chage", "visudo", "sshd", "dom0-ssh")
E810_VFS = ["0000:5e:01.0", "0000:5e:01.1"]
SDP_VFS = ["0000:03:02.0", "0000:03:02.1"]
TPL_UUID = "11111111-tpl0-0000-0000-000000000000"
NET_UUID = "22222222-net0-0000-0000-000000000000"
SRIOV_UUID = "44444444-sriov-0000-0000-000000000000"
MEMBERS = [{"name": "dpu-01", "kind": "dpu", "host": "tb-01-xcp"},
           {"name": "tg-01", "kind": "nic", "host": "tb-01-xcp"}]


def vm_uuid(name):
    """A real-shaped XO VM id (xapi UUID), stable per name: P-0d only ever destroys ids of this shape."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, name))


def _can_become() -> bool:
    """Can a `become: true` task run here without a password prompt? True as root and with
    passwordless sudo (CI); False on a laptop where sudo asks for a password."""
    if os.geteuid() == 0:
        return True
    try:
        return subprocess.run(["sudo", "-n", "true"], stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


# Where sudo needs a password, every play runs with become off (the extra var overrides the
# tasks' `become: true`). Nothing here needs root: the hosts are local, the commands are the
# fakelab script and every path is a temp dir. Root and CI keep become on, as before.
CAN_BECOME = _can_become()


def clean_state():
    return {"vms": {}, "templates": {"tpl-ubuntu2204-dao": TPL_UUID},
            "networks": {"Pool-wide network associated with eth0": NET_UUID,
                         "SRIOV-E810": SRIOV_UUID},
            "assignable": E810_VFS + SDP_VFS, "sriov_vfs": E810_VFS,
            "lab_procs": 0, "units": {}, "pingable": [],
            "files": {}}


class Lab:
    def __init__(self, tmp_path):
        self.dir = tmp_path
        self.state_path = tmp_path / "state.json"
        self.log_path = tmp_path / "calls.log"
        self.out_path = tmp_path / "out.json"
        bindir = tmp_path / "bin"
        bindir.mkdir()
        fake = bindir / "fakelab"
        shutil.copy(os.path.join(REPO, "tests", "fakelab.py"), fake)
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        for name in FAKES:
            (bindir / name).symlink_to(fake)
        self.bindir = bindir
        self.set(clean_state())
        self.log_path.write_text("")
        inv = {"all": {"vars": {"ansible_connection": "local",
                                "ansible_python_interpreter": "{{ ansible_playbook_python }}"},
                       "children": {
                           "xcp_hosts": {"hosts": {"tb-01-xcp": {
                               "ansible_host": "10.68.0.52", "mgmt_bridge": "xenbr0",
                               "e810_vfs": E810_VFS, "sdp_vfs": SDP_VFS,
                               "mgmt_network": "Pool-wide network associated with eth0",
                               "sr_uuid": "33333333-sr00", "xo_pool": "pool-tb01",
                               "sriov_networks": {"e810-vf": "SRIOV-E810",
                                                  "sdp": "SRIOV-E810"}}}},
                           "dpus": {"hosts": {"dpu-01": {"ansible_host": "10.68.0.190"}}}}}}
        self.inventory = tmp_path / "hosts.json"
        self.inventory.write_text(json.dumps(inv))

    def set(self, state):
        self.state_path.write_text(json.dumps(state))

    def state(self):
        return json.loads(self.state_path.read_text())

    def calls(self, name=None):
        rows = [json.loads(l) for l in self.log_path.read_text().splitlines() if l]
        return [r for r in rows if name is None or r[0] == name]

    def run(self, playbook, roles_path=None, **extravars):
        ev = {"reservation_id": 12, "setup": "tb-01", "usecase": "vpp", "user": "alice",
              "ssh_pubkey": "ssh-ed25519 AAAAalice alice@laptop", "diy": False,
              "daolab_members": MEMBERS, "daolab_output_file": str(self.out_path),
              "daolab_xo": "daolab-xo", "daolab_dom0_ssh": "dom0-ssh",
              # never the test machine's own /sys or /dev/hugepages (release_hugepages writes)
              "daolab_sysfs": str(self.dir / "sys"), "daolab_hugetlbfs": str(self.dir / "hugepages"),
              # tests must never act on the test machine's real paths (/etc/daolab, /tmp: cleanup)
              "daolab_dpu_root": str(self.dir / "dpu-root"),
              "otel_agent_config": str(self.dir / "etc" / "otelcol.yaml")}
        if not CAN_BECOME:
            ev["ansible_become"] = False
        ev.update(extravars)
        evfile = self.dir / "extravars.json"
        evfile.write_text(json.dumps(ev))
        env = {**os.environ, "PATH": f"{self.bindir}:{os.environ['PATH']}",
               "FAKELAB_STATE": str(self.state_path), "FAKELAB_LOG": str(self.log_path),
               "FAKELAB_UNIT_DIR": str(self.dir),
               "ANSIBLE_CONFIG": os.path.join(REPO, "playbooks", "ansible.cfg"),
               "ANSIBLE_NOCOLOR": "1", "ANSIBLE_LOCAL_TEMP": str(self.dir / "tmp"),
               "ANSIBLE_HOME": str(self.dir / "ansible-home")}
        if roles_path:
            env["ANSIBLE_ROLES_PATH"] = f"{roles_path}:{os.path.join(REPO, 'playbooks', 'roles')}"
        if self.out_path.exists():
            self.out_path.unlink()
        p = subprocess.run([ANSIBLE, "-i", str(self.inventory),
                            os.path.join(REPO, "playbooks", playbook), "-e", f"@{evfile}"],
                           env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           timeout=300)
        self.stdout = p.stdout + p.stderr
        return p.returncode

    def output(self):
        return json.loads(self.out_path.read_text())


@pytest.fixture
def lab(tmp_path):
    return Lab(tmp_path)


def dirty(state, rid=12):
    """What a half-torn-down reservation 12 leaves: a running VM holding a VF, a lab session,
    a running DPU app, and an address that still answers."""
    state["vms"][f"daolab-r{rid}-sink"] = {"uuid": vm_uuid(f"daolab-r{rid}-sink"), "power": "running",
                                           "other_config": {"pci": "0/0000:5e:01.1"},
                                           "xenstore": {}, "vifs": [], "ip": "10.30.0.101"}
    state["assignable"].remove("0000:5e:01.1")
    state["lab_procs"] = 3
    state["units"]["daolab-app-dao-vpp.service"] = "active"
    state["pingable"].append("10.30.0.101")
    return state


# ---- B-70: verify_clean.yml ------------------------------------------------------------

def test_verify_clean_on_a_clean_testbed_reports_nothing(lab):
    assert lab.run("verify_clean.yml", daolab_leases=["10.30.0.100"]) == 0, lab.stdout
    assert lab.output() == []
    assert lab.calls("daolab-xo") and lab.calls("ping")                # it did look (XO, B-93)
    assert not lab.calls("xe") and not lab.calls("xl")                  # never on the dom0


def test_verify_clean_reports_every_kind_of_residue(lab):
    lab.set(dirty(clean_state()))
    assert lab.run("verify_clean.yml", daolab_leases=["10.30.0.100", "10.30.0.101"]) == 0, lab.stdout
    assert sorted(lab.output()) == sorted([
        "vm:daolab-r12-sink", "dpu_session:lab",       # its VF goes with the VM (SR-IOV VIF)
        "dpu_app:daolab-app-dao-vpp.service", "ip:10.30.0.101"])


def test_verify_clean_ignores_other_reservations(lab):
    state = clean_state()
    state["vms"]["daolab-r120-sink"] = {"uuid": "vm-other", "power": "halted",
                                        "other_config": {}, "xenstore": {}, "vifs": [], "ip": None}
    state["vms"]["my-own-vm"] = {"uuid": "vm-mine", "power": "halted", "other_config": {},
                                 "xenstore": {}, "vifs": [], "ip": None}
    lab.set(state)
    assert lab.run("verify_clean.yml") == 0, lab.stdout
    assert lab.output() == []


def test_verify_clean_is_read_only(lab):
    lab.set(dirty(clean_state()))
    before = lab.state()
    lab.run("verify_clean.yml", daolab_leases=["10.30.0.101"])
    assert lab.state() == before


def _hugepages(lab, n):
    """A fake sysfs with n 512 MB hugepages reserved (SmartNIC's launch takes six)."""
    d = lab.dir / "sys" / "kernel" / "mm" / "hugepages" / "hugepages-524288kB"
    d.mkdir(parents=True, exist_ok=True)
    (d / "nr_hugepages").write_text(f"{n}\n")
    return d / "nr_hugepages"


def test_verify_clean_reports_hugepages_left_reserved(lab):
    _hugepages(lab, 6)
    assert lab.run("verify_clean.yml", daolab_sysfs=str(lab.dir / "sys")) == 0, lab.stdout
    assert lab.output() == ["dpu_hugepages:6"]


def test_verify_clean_accepts_hugepages_at_the_baseline(lab):
    _hugepages(lab, 2)                                    # nginx-tls's two pages are the baseline
    assert lab.run("verify_clean.yml", daolab_sysfs=str(lab.dir / "sys")) == 0, lab.stdout
    assert lab.output() == []


# ---- B-72: reconcile.yml ---------------------------------------------------------------

def test_reconcile_destroys_every_kind_of_residue_and_verify_then_agrees(lab):
    lab.set(dirty(clean_state()))
    assert lab.run("reconcile.yml") == 0, lab.stdout
    st = lab.state()
    assert st["vms"] == {}                                            # VM destroyed
    assert sorted(st["assignable"]) == sorted(E810_VFS + SDP_VFS)     # its VF is back
    assert st["lab_procs"] == 0                                       # sessions killed
    assert st["units"] == {"daolab-app-dao-vpp.service": "inactive"}  # app stopped
    st["pingable"] = []                                               # the VM was what answered
    lab.set(st)
    assert lab.run("verify_clean.yml", daolab_leases=["10.30.0.101"]) == 0, lab.stdout
    assert lab.output() == []


def test_reconcile_gives_the_hugepages_back(lab):
    nr = _hugepages(lab, 6)
    assert lab.run("reconcile.yml", daolab_sysfs=str(lab.dir / "sys")) == 0, lab.stdout
    assert nr.read_text().strip() == "2"
    assert lab.run("verify_clean.yml", daolab_sysfs=str(lab.dir / "sys")) == 0, lab.stdout
    assert lab.output() == []


def test_reconcile_destroys_through_xen_orchestra_and_never_logs_in_to_a_dom0(lab):
    lab.set(dirty(clean_state()))
    assert lab.run("reconcile.yml") == 0, lab.stdout
    assert ["daolab-xo", "destroy", "--vm", vm_uuid("daolab-r12-sink")] in lab.calls("daolab-xo")
    assert not lab.calls("xe") and not lab.calls("xl")                 # B-93: XO only


def test_reconcile_is_safe_on_a_clean_testbed_and_changes_nothing(lab):
    before = lab.state()
    assert lab.run("reconcile.yml") == 0, lab.stdout
    assert lab.state() == before
    assert not [c for c in lab.calls("daolab-xo") if c[1] == "destroy"]
    assert not lab.calls("loginctl") and not lab.calls("pkill")


def test_reconcile_leaves_other_reservations_and_foreign_vms_alone(lab):
    st = dirty(clean_state())
    for name in ("daolab-r120-sink", "daolab-r1-tgen", "admin-scratch"):
        st["vms"][name] = _vm(name, power="halted")
    lab.set(st)
    assert lab.run("reconcile.yml") == 0, lab.stdout
    assert sorted(lab.state()["vms"]) == ["admin-scratch", "daolab-r1-tgen", "daolab-r120-sink"]


def test_reconcile_ignores_a_caller_supplied_list_and_destroys_only_its_own_reservation(lab):
    """P-0d: reconcile.yml takes no VM list from its caller (the B-73 override is gone): it destroys
    exactly the daolab-r<reservation_id>-* VMs of XO's own listing, by XO id."""
    st = clean_state()
    for name in ("daolab-r12-sink", "daolab-r999-x", "daolab-r998-y"):
        st["vms"][name] = _vm(name)
    lab.set(st)
    assert lab.run("reconcile.yml", reservation_id=12,
                   daolab_vm_names=["daolab-r999-x", "daolab-r998-y"]) == 0, lab.stdout
    assert sorted(lab.state()["vms"]) == ["daolab-r998-y", "daolab-r999-x"]
    assert [c for c in lab.calls("daolab-xo") if c[1] == "destroy"] == \
        [["daolab-xo", "destroy", "--vm", vm_uuid("daolab-r12-sink")]]


def test_reconcile_skips_a_listed_vm_whose_id_is_not_a_uuid(lab):
    """P-0d: even ids from XO's own listing are destroyed only if they have the strict XO id shape."""
    st = clean_state()
    st["vms"]["daolab-r12-sink"] = _vm("daolab-r12-sink")
    st["vms"]["daolab-r12-odd"] = {**_vm("daolab-r12-odd"), "uuid": "{{ 7 * 7 }}"}
    lab.set(st)
    assert lab.run("reconcile.yml") == 0, lab.stdout
    assert sorted(lab.state()["vms"]) == ["daolab-r12-odd"]


def test_reconcile_twice_in_a_row(lab):
    lab.set(dirty(clean_state()))
    assert lab.run("reconcile.yml") == 0, lab.stdout
    after_first = lab.state()
    assert lab.run("reconcile.yml") == 0, lab.stdout
    assert lab.state() == after_first


# ---- B-73: orphans.yml -------------------------------------------------------------------

def _vm(name, power="running"):
    return {"uuid": vm_uuid(name), "power": power, "other_config": {}, "xenstore": {},
            "vifs": [], "ip": None}


def _ids_file(lab, ids):
    path = lab.dir / "vm-ids.json"
    path.write_text(json.dumps(list(ids)))
    return str(path)


def test_orphans_lists_every_daolab_tagged_vm(lab):
    st = clean_state()
    for name in ("daolab-r999-x", "daolab-r12-sink", "admin-scratch", "daolab-notes"):
        st["vms"][name] = _vm(name)
    lab.set(st)
    assert lab.run("orphans.yml") == 0, lab.stdout
    assert sorted(lab.output(), key=lambda v: v["name"]) == [          # P-0d: XO id + name pairs
        {"id": vm_uuid("daolab-r12-sink"), "name": "daolab-r12-sink"},
        {"id": vm_uuid("daolab-r999-x"), "name": "daolab-r999-x"}]
    assert lab.state() == st                                          # list mode is read-only


def test_orphans_destroys_exactly_the_given_ids(lab):
    st = clean_state()
    for name in ("daolab-r999-x", "daolab-r998-y", "daolab-r12-sink"):
        st["vms"][name] = _vm(name, power="halted" if name.endswith("y") else "running")
    lab.set(st)
    ids = [vm_uuid("daolab-r999-x"), vm_uuid("daolab-r998-y"), vm_uuid("daolab-r1-not-there")]
    assert lab.run("orphans.yml", daolab_vm_ids_file=_ids_file(lab, ids)) == 0, lab.stdout
    assert sorted(lab.state()["vms"]) == ["daolab-r12-sink"]
    assert lab.out_path.exists() is False                             # destroy mode reports nothing


def test_orphans_never_destroys_a_vm_that_only_shares_a_name(lab):
    """The list and destroy halves are two runs: a VM re-made under the same name in between has a new
    XO id, so the sweep that listed the old one leaves it alone (names could not tell them apart)."""
    st = clean_state()
    st["vms"]["daolab-r999-x"] = {**_vm("daolab-r999-x"), "uuid": str(uuid.uuid4())}
    lab.set(st)
    assert lab.run("orphans.yml", daolab_vm_ids_file=_ids_file(lab, [vm_uuid("daolab-r999-x")])) == 0, \
        lab.stdout
    assert sorted(lab.state()["vms"]) == ["daolab-r999-x"]


# ---- B-83: the otel_agent role ------------------------------------------------------------

def _role_play(lab, role, tasks_from="main", **role_vars):
    """A one-play wrapper that runs a role on dpu-01 (roles from playbooks/roles)."""
    import yaml
    play = [{"hosts": "dpu-01", "gather_facts": False, "tasks": [
        {"ansible.builtin.include_role": {"name": role, "tasks_from": tasks_from},
         "vars": role_vars},
        {"ansible.builtin.copy": {"content": "{{ otel_agent_config_text | default('') }}",
                                  "dest": str(lab.dir / "rendered.yaml")},
         "delegate_to": "localhost"}]}]
    path = lab.dir / "wrapper.yml"
    path.write_text(yaml.safe_dump(play, sort_keys=False))
    return path


def _agent_vars(lab, **over):
    v = {"otel_agent_collector": "otel.lab:4317",
         "otel_agent_attributes": {"daolab.reservation": "12", "daolab.user": "alice",
                                   "daolab.role": "vpp", "daolab.setup": "tb-01",
                                   "host": "dpu-01"},
         "otel_agent_scrape_targets": [{"job": "vpp", "target": "127.0.0.1:9273"}],
         "otel_agent_bin": str(lab.dir / "otelcol-contrib"),
         "otel_agent_config": str(lab.dir / "etc" / "otelcol.yaml"),
         "otel_agent_unit_dir": str(lab.dir)}
    v.update(over)
    return v


def run_role(lab, path):
    return lab.run(str(path))


def test_otel_agent_retries_a_failed_download_before_failing(lab):
    """mistakes.md Q13: a just-booted VM may not resolve github.com yet; the download is retried."""
    path = _role_play(lab, "otel_agent", **_agent_vars(
        lab, otel_agent_home=str(lab.dir / "lib"),
        otel_agent_download_url="http://127.0.0.1:9/otelcol-contrib.tar.gz",
        otel_agent_download_retries=2, otel_agent_download_delay=0))
    assert run_role(lab, path) != 0
    assert lab.stdout.count("FAILED - RETRYING") == 2, lab.stdout[-2000:]


def test_otel_agent_renders_the_daolab_attributes_and_starts_the_unit(lab):
    import yaml
    (lab.dir / "otelcol-contrib").write_text("#!/bin/sh\n")        # "installed" already
    path = _role_play(lab, "otel_agent", **_agent_vars(lab))
    assert run_role(lab, path) == 0, lab.stdout
    cfg = yaml.safe_load((lab.dir / "etc" / "otelcol.yaml").read_text())
    attrs = {a["key"]: a["value"] for a in cfg["processors"]["resource"]["attributes"]}
    assert attrs == {"daolab.reservation": "12", "daolab.user": "alice", "daolab.role": "vpp",
                     "daolab.setup": "tb-01", "host": "dpu-01"}
    assert all(a["action"] == "upsert" for a in cfg["processors"]["resource"]["attributes"])
    jobs = {j["job_name"]: j["static_configs"][0]["targets"]
            for j in cfg["receivers"]["prometheus"]["config"]["scrape_configs"]}
    assert jobs == {"daolab-agent": ["127.0.0.1:8888"], "vpp": ["127.0.0.1:9273"]}
    assert cfg["exporters"]["otlp"] == {"endpoint": "otel.lab:4317", "tls": {"insecure": True}}
    assert cfg["service"]["pipelines"]["metrics/ssh"]["processors"][0] == "attributes/ssh"
    assert "httpcheck" not in cfg["receivers"]
    assert lab.state()["units"]["daolab-otel.service"] == "active"
    unit = (lab.dir / "daolab-otel.service").read_text()
    assert f"--config {lab.dir / 'etc' / 'otelcol.yaml'}" in unit


def test_otel_agent_second_run_restarts_nothing(lab):
    (lab.dir / "otelcol-contrib").write_text("#!/bin/sh\n")
    path = _role_play(lab, "otel_agent", **_agent_vars(lab))
    run_role(lab, path)
    restarts = len([c for c in lab.calls("systemctl") if c[1] == "restart"])
    assert run_role(lab, path) == 0, lab.stdout
    assert len([c for c in lab.calls("systemctl") if c[1] == "restart"]) == restarts


def test_otel_agent_without_a_collector_does_nothing(lab):
    path = _role_play(lab, "otel_agent", **_agent_vars(lab, otel_agent_collector=""))
    assert run_role(lab, path) == 0, lab.stdout
    assert not (lab.dir / "etc").exists() and not lab.calls("systemctl")


def test_otel_agent_render_only_for_cloud_init(lab):
    import yaml
    path = _role_play(lab, "otel_agent", tasks_from="render",
                      **_agent_vars(lab, otel_agent_scrape_targets=[], otel_agent_ssh_check=True,
                                    otel_agent_httpcheck=["https://10.30.0.100/"]))
    assert run_role(lab, path) == 0, lab.stdout
    cfg = yaml.safe_load((lab.dir / "rendered.yaml").read_text())
    assert cfg["receivers"]["httpcheck"]["targets"][0]["endpoint"] == "https://10.30.0.100/"
    assert cfg["receivers"]["httpcheck"]["targets"][0]["headers"] == {"Connection": "close"}
    assert "httpcheck" in cfg["service"]["pipelines"]["metrics"]["receivers"]
    assert not lab.calls("systemctl")                               # nothing installed


def test_otel_agent_on_a_vm_writes_its_config_and_starts_the_agent(lab):
    """B-86: host_vm renders the VM's config; vm.yml writes it over SSH (too big for xenstore)."""
    (lab.dir / "otelcol-contrib").write_text("#!/bin/sh\n")
    path = _role_play(lab, "otel_agent", tasks_from="vm",
                      **_agent_vars(lab, otel_agent_vm_config="# rendered by host_vm\n"))
    assert run_role(lab, path) == 0, lab.stdout
    assert (lab.dir / "etc" / "otelcol.yaml").read_text() == "# rendered by host_vm\n"
    assert lab.state()["units"]["daolab-otel.service"] == "active"
    assert f"--config {lab.dir / 'etc' / 'otelcol.yaml'}" in (lab.dir / "daolab-otel.service").read_text()


def test_otel_agent_on_a_vm_without_a_rendered_config_says_so(lab):
    (lab.dir / "otelcol-contrib").write_text("#!/bin/sh\n")
    path = _role_play(lab, "otel_agent", tasks_from="vm", **_agent_vars(lab))
    assert run_role(lab, path) != 0
    assert "host_vm did not render one" in lab.stdout
    assert not lab.calls("systemctl")


def test_otel_agent_on_a_vm_without_a_collector_does_nothing(lab):
    path = _role_play(lab, "otel_agent", tasks_from="vm", **_agent_vars(lab, otel_agent_collector=""))
    assert run_role(lab, path) == 0, lab.stdout
    assert not lab.calls("systemctl")


def test_otel_agent_accepts_a_single_url_for_httpcheck(lab):
    import yaml
    path = _role_play(lab, "otel_agent", tasks_from="render",
                      **_agent_vars(lab, otel_agent_httpcheck="https://10.30.0.100/"))
    assert run_role(lab, path) == 0, lab.stdout
    cfg = yaml.safe_load((lab.dir / "rendered.yaml").read_text())
    assert [t["endpoint"] for t in cfg["receivers"]["httpcheck"]["targets"]] == ["https://10.30.0.100/"]


# ---- B-80: deploy.yml ----------------------------------------------------------------------

import base64                                                     # noqa: E402
import types                                                      # noqa: E402
import threading                                                  # noqa: E402
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: E402

import yaml                                                       # noqa: E402

VPP_ROLES = {"vpp": {"on": "dpu", "app": "dao-vpp", "upstream": "sink"},
             "tgen": {"on": "tg_host", "vm": "tpl-ubuntu2204-dao", "install": ["trex", "pktgen"],
                      "connect": "e810-vf"},
             "sink": {"on": "dpu_host", "vm": "tpl-ubuntu2204-dao", "install": ["sink"],
                      "connect": "e810-vf"}}
VPP_VERIFY = {"from": "tgen", "cmd": "pktgen -t {sink_ip} --rate 10mpps", "expect": "rx == tx"}


@pytest.fixture
def api():
    """A fake daolab API for the playbook callbacks: leases (lowest free, idempotent),
    conflicts, vm-ip. Records every call."""
    st = {"calls": [], "leases": {}, "blocked": set(), "next": 100}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            st["calls"].append((self.path, self.headers.get("X-Daolab-Secret"), body))
            if self.path == "/internal/leases":
                key = (int(body["reservation_id"]), body["role"])
                if key not in st["leases"]:
                    st["leases"][key] = f"10.30.0.{st['next']}"
                    st["next"] += 1
                reply = {"ip": st["leases"][key], "role": body["role"]}
            elif self.path == "/internal/leases/conflict":
                key = next(k for k, v in st["leases"].items() if v == body["ip"])
                st["blocked"].add(body["ip"])
                st["leases"][key] = f"10.30.0.{st['next']}"
                st["next"] += 1
                reply = {"ip": st["leases"][key], "replaced": body["ip"]}
            else:
                reply = {"ok": True}
            raw = json.dumps(reply).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *a):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    st["url"] = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield st
    httpd.shutdown()
    httpd.server_close()


VPP_BOOKS = ("03_install", "04_configure_02", "08_prepare_04", "09_configure_04",
             "10_verify_04", "11_cleanup_04")
SMARTNIC_BOOKS = ("01_build", "02_launch_verify", "03_cleanup")


@pytest.fixture
def books(tmp_path):
    """Stand-ins for Akshay's runbook playbooks (VPP_ansible/, dao-smartnic/): each one only
    records that it ran, so the tests check which steps a wrapper picks for a board state.
    Plus a fake sysfs whose live port (0002:04:00.0) sits on `driver`."""
    root = tmp_path / "books"
    ran = tmp_path / "books-ran.log"
    effect = {"03_install": "fakeproc install vpp", "10_verify_04": "fakeproc start vpp_main",
              "11_cleanup_04": "fakeproc stop vpp_main", "02_launch_verify": "fakeproc start dao-smart-nic",
              "03_cleanup": "fakeproc stop dao-smart-nic"}
    for sub, names in (("vpp", VPP_BOOKS), ("smartnic", SMARTNIC_BOOKS)):
        (root / sub).mkdir(parents=True)
        for name in names:
            cmd = f"echo {name} >> {ran}" + (f" && {effect[name]}" if name in effect else "")
            (root / sub / f"{name}.yml").write_text(yaml.safe_dump([{
                "hosts": "dpu", "gather_facts": False, "tasks": [
                    {"ansible.builtin.shell": cmd, "changed_when": False}]}]))
    sysfs = tmp_path / "sys"
    dev = sysfs / "bus" / "pci" / "devices" / "0002:04:00.0"
    dev.mkdir(parents=True)
    (sysfs / "bus" / "pci" / "drivers" / "rvu_nicpf").mkdir(parents=True)
    (sysfs / "bus" / "pci" / "drivers" / "vfio-pci").mkdir(parents=True)

    def port_on(driver):
        link = dev / "driver"
        if link.is_symlink():
            link.unlink()
        link.symlink_to(sysfs / "bus" / "pci" / "drivers" / driver)

    port_on("rvu_nicpf")
    (dev / "driver_override").write_text("(null)\n")                  # after a reboot
    return types.SimpleNamespace(
        vars={"daolab_vpp_books": str(root / "vpp"), "daolab_smartnic_books": str(root / "smartnic"),
              "daolab_sysfs": str(sysfs), "smartnic_binary": str(tmp_path / "dao-smart-nic"),
              "restore_before": str(tmp_path / "smartnic-restore" / "pci-before.txt"),
              "app_exporter_bin": str(tmp_path / "daolab-app-exporter"),
              "app_exporter_unit_dir": str(tmp_path), "ansible_become": False,
              "dpu_access_root": str(tmp_path / "root")},
        ran=lambda: ran.read_text().split() if ran.exists() else [],
        port_on=port_on, binary=tmp_path / "dao-smart-nic", reset=lambda: ran.unlink(missing_ok=True),
        override=lambda: (dev / "driver_override").read_text().strip())


def deploy(lab, api, books, **over):
    marker = lab.dir / "hw_class"
    if not marker.exists():
        marker.write_text("sdp-pf1-vf8\n")
    ev = {"usecase": "vpp", "hw_class": "sdp-pf1-vf8", "daolab_roles": VPP_ROLES,
          "daolab_verify": VPP_VERIFY, "daolab_api_url": api["url"],
          "daolab_internal_secret": "s3", "daolab_otel_collector": "", "daolab_app": "dao-vpp",
          "daolab_deploy_vms": True, "allow_destructive_changes": True, "allow_launch": True,
          "allow_cleanup": True, "ebf_marker": str(marker),
          "host_vm_control_pubkey": "ssh-ed25519 AAAAdaolab daolab@engine",
          "host_vm_ip_retries": 2, "host_vm_ip_delay": 0, "daolab_vm_connection": "local",
          "daolab_no_log": False, **books.vars}
    ev.update(over)
    return lab.run("deploy.yml", **ev)


def with_traffic(lab, **out):
    st = lab.state()
    st["traffic"] = out
    lab.set(st)


def seed(vm, key):
    return base64.b64decode(vm["xenstore"][f"vm-data/daolab/{key}"]).decode()


def test_deploy_vpp_end_to_end(lab, api, books):
    with_traffic(lab, pktgen="tx 1000 rx 1000: rx == tx")
    assert deploy(lab, api, books) == 0, lab.stdout[-3000:]
    st = lab.state()
    # the VMs, on their leased addresses, sink and tgen sorted by role name
    assert sorted(st["vms"]) == ["daolab-r12-sink", "daolab-r12-tgen"]
    sink, tgen = st["vms"]["daolab-r12-sink"], st["vms"]["daolab-r12-tgen"]
    assert (sink["power"], sink["ip"], tgen["ip"]) == ("running", "10.30.0.100", "10.30.0.101")
    # B-93: each e810-vf role gets a VIF on the SR-IOV network; xapi hands it a free VF on start
    assert [v["network"] for v in sink["vifs"]] == ["template", SRIOV_UUID]
    assert {sink["other_config"]["pci"], tgen["other_config"]["pci"]} == \
        {"0/0000:5e:01.0", "0/0000:5e:01.1"}
    assert sorted(st["assignable"]) == sorted(SDP_VFS)
    assert all(vm["memory_fixed"] and "daolab-r12" in vm["tags"] for vm in st["vms"].values())
    assert not lab.calls("xe") and not lab.calls("xl")                 # never on the dom0
    # the cloud-init seed: owner key on the owner's login only, the service key elsewhere
    ud = yaml.safe_load(seed(sink, "user-data"))
    users = {u["name"]: u["ssh_authorized_keys"] for u in ud["users"]}
    assert users == {"alice": ["ssh-ed25519 AAAAalice alice@laptop"],
                     "daolab": ["ssh-ed25519 AAAAdaolab daolab@engine"]}
    assert ud["packages"] == ["iperf3"]
    net = yaml.safe_load(seed(sink, "network-config"))
    assert net["ethernets"]["mgmt0"]["addresses"] == ["10.30.0.100/24"]
    assert net["ethernets"]["data0"] == {"match": {"driver": "iavf"},
                                         "addresses": ["10.65.0.37/24"]}
    assert "pktgen-dpdk" in yaml.safe_load(seed(tgen, "user-data"))["packages"]
    # the DPU app: Akshay's VPP runbook steps for a board at rest, then its health exporter
    assert books.ran() == ["03_install", "04_configure_02", "08_prepare_04", "09_configure_04",
                           "10_verify_04"]
    assert st["units"]["daolab-app-exporter.service"] == "active"
    unit = (lab.dir / "daolab-app-exporter.service").read_text()
    assert "--app vpp --vpp-socket /run/vpp/cli.sock" in unit
    # the callbacks: leases for the VM roles, vm-ip for all three (the DPU: its static address)
    leases = [b["role"] for p, _, b in api["calls"] if p == "/internal/leases"]
    assert sorted(leases) == ["sink", "tgen"]
    posted = {b["role"]: b["ip"] for p, _, b in api["calls"] if p == "/internal/vm-ip"}
    assert posted == {"vpp": "10.68.0.190", "sink": "10.30.0.100", "tgen": "10.30.0.101"}
    assert all(secret == "s3" for _, secret, _ in api["calls"])
    # verify ran pktgen against the sink's DATA address
    assert ["pktgen", "-t", "10.65.0.37", "--rate", "10mpps"] in lab.calls("pktgen")


def test_deploy_with_a_collector_starts_the_agent_on_every_vm(lab, api, books):
    """B-86: the VM health rules (vms_up, ssh_reachable) need an agent inside each VM."""
    with_traffic(lab, pktgen="tx 1000 rx 1000: rx == tx")
    (lab.dir / "otelcol-contrib").write_text("#!/bin/sh\n")
    assert deploy(lab, api, books, daolab_otel_collector="10.10.1.111:4317",
                  otel_agent_bin=str(lab.dir / "otelcol-contrib"),
                  otel_agent_config=str(lab.dir / "{{ inventory_hostname }}.yaml"),
                  otel_agent_unit_dir=str(lab.dir)) == 0, lab.stdout[-3000:]
    assert "step: otel_agent_vm" in lab.stdout
    recap = {l.split()[0] for l in lab.stdout.splitlines() if " : ok=" in l}
    for vm in ("daolab-r12-sink", "daolab-r12-tgen"):
        assert vm in recap, recap                                  # the VM play reached it
        assert seed(lab.state()["vms"][vm], "otel") == ""          # E2BIG: never in xenstore
        cfg = yaml.safe_load((lab.dir / f"{vm}.yaml").read_text())     # written over SSH
        assert cfg["exporters"]["otlp"]["endpoint"] == "10.10.1.111:4317"
        roles = {a["key"]: a["value"] for a in cfg["processors"]["resource"]["attributes"]}
        assert roles["daolab.role"] == vm.rsplit("-", 1)[1] and roles["host"] == vm
    assert lab.state()["units"]["daolab-otel.service"] == "active"


def test_every_seed_value_fits_the_xenstore_quota(lab, api, books):
    """B-86: a value over oxenstored's quota-maxsize (2048) fails VM.start with E2BIG."""
    with_traffic(lab, pktgen="rx == tx")
    (lab.dir / "otelcol-contrib").write_text("#!/bin/sh\n")
    assert deploy(lab, api, books, daolab_otel_collector="10.10.1.111:4317",
                  otel_agent_bin=str(lab.dir / "otelcol-contrib"),
                  otel_agent_config=str(lab.dir / "{{ inventory_hostname }}.yaml"),
                  otel_agent_unit_dir=str(lab.dir)) == 0, lab.stdout[-3000:]
    for vm in lab.state()["vms"].values():
        sizes = {k: len(v) for k, v in vm["xenstore"].items()}
        assert all(n < 2048 for n in sizes.values()), sizes


def test_a_seed_value_over_the_quota_stops_the_deploy_and_names_the_key(lab, api, books):
    """B-86 / AUD-06: the check names the key and its size; it never prints the value."""
    with_traffic(lab, pktgen="rx == tx")
    pw = "Pw0rdPw0rdPw0rd3"
    assert deploy(lab, api, books, ssh_pubkey="", daolab_access_password=pw,
                  host_vm_xenstore_max=200) != 0
    assert "vm-data/daolab/user-data is " in lab.stdout and "xenstore takes < 200" in lab.stdout
    assert pw not in lab.stdout
    assert all(not vm.get("xenstore") for vm in lab.state()["vms"].values())   # nothing seeded


def test_a_paused_vm_stops_the_deploy_instead_of_another_start(lab, api, books):
    """B-86: a start that failed half way leaves the VM paused; starting it again cannot work."""
    with_traffic(lab, pktgen="rx == tx")
    assert deploy(lab, api, books) == 0, lab.stdout[-3000:]
    st = lab.state()
    st["vms"]["daolab-r12-sink"]["power"] = "paused"
    lab.set(st)
    assert deploy(lab, api, books) != 0
    assert "daolab-r12-sink is paused, not Running or Halted" in lab.stdout
    assert "step: verify" not in lab.stdout.split("daolab-r12-sink is paused")[1]


def test_deploy_without_a_collector_reaches_no_vm(lab, api, books):
    with_traffic(lab, pktgen="rx == tx")
    assert deploy(lab, api, books) == 0, lab.stdout[-3000:]
    assert "step: otel_agent_vm" not in lab.stdout


def test_deploy_twice_changes_nothing(lab, api, books):
    with_traffic(lab, pktgen="rx == tx")
    assert deploy(lab, api, books) == 0, lab.stdout[-3000:]
    st = lab.state()                                   # what the first run left: VPP up on vfio
    st["installed"], st["procs"] = ["vpp"], ["vpp_main"]
    lab.set(st)
    books.port_on("vfio-pci")
    first = lab.state()
    assert deploy(lab, api, books) == 0, lab.stdout[-3000:]
    assert lab.state()["vms"] == first["vms"]
    recap = [l for l in lab.stdout.splitlines() if " : ok=" in l]
    assert recap and all("changed=0" in l for l in recap), "\n".join(recap)


def test_a_conflicting_address_is_swapped_before_use(lab, api, books):
    st = clean_state()
    st["pingable"] = ["10.30.0.100"]                      # something squats on the first lease
    st["traffic"] = {"pktgen": "rx == tx"}
    lab.set(st)
    assert deploy(lab, api, books) == 0, lab.stdout[-3000:]
    assert api["blocked"] == {"10.30.0.100"}
    assert {v["ip"] for v in lab.state()["vms"].values()} == {"10.30.0.101", "10.30.0.102"}
    # B-97: the check is ARP from the VM's dom0, on its management bridge; never ICMP
    probes = lab.calls("dom0-ssh")
    assert probes and all(c[1] == "10.68.0.52" and c[2:6] == ["arping", "-c", "2", "-w"]
                          and c[7:9] == ["-I", "xenbr0"] for c in probes)
    assert {c[-1] for c in lab.calls("arping")} >= {"10.30.0.100", "10.30.0.101"}
    assert not lab.calls("ping")


def test_an_unreachable_dom0_fails_the_lease_instead_of_passing_as_free(lab, api, books):
    st = clean_state()
    st["dom0_down"] = True
    lab.set(st)
    assert deploy(lab, api, books) != 0
    assert "Connection timed out" in lab.stdout
    assert lab.state()["vms"] == {}                       # nothing created on an unchecked address


def test_a_failed_verify_fails_the_deploy_and_says_why(lab, api, books):
    with_traffic(lab, pktgen="tx 1000 rx 3")
    assert deploy(lab, api, books) != 0
    assert "verify failed: 'rx == tx' not in the output" in lab.stdout


def test_a_board_on_another_personality_stops_with_the_manual_flash_message(lab, api, books):
    (lab.dir / "hw_class").write_text("vf-only\n")
    assert deploy(lab, api, books) != 0
    assert "ebf_set stub: board is vf-only, use case needs sdp-pf1-vf8" in lab.stdout
    assert lab.state()["vms"] == {}                       # nothing cloned on a wrong board


def test_a_missing_template_is_named(lab, api, books):
    st = clean_state()
    st["templates"] = {}
    lab.set(st)
    assert deploy(lab, api, books) != 0
    assert "template tpl-ubuntu2204-dao is not on tb-01-xcp" in lab.stdout


def test_running_out_of_vfs_is_named(lab, api, books):
    assert deploy(lab, api, books, daolab_roles={**VPP_ROLES, "extra": {
        "on": "tg_host", "vm": "tpl-ubuntu2204-dao", "install": [], "connect": "e810-vf"}}) != 0
    # B-93: the SR-IOV network has no third VF; XO refuses the start and the deploy says so
    assert "step: start_vm extra" in lab.stdout and "SRIOV" in lab.stdout


def test_an_unknown_install_id_is_refused(lab, api, books):
    roles = {**VPP_ROLES, "sink": {**VPP_ROLES["sink"], "install": ["nope"]}}
    assert deploy(lab, api, books, daolab_roles=roles) != 0
    assert "install id 'nope' has no packages" in lab.stdout


def test_deploy_diy_makes_bare_vms_only(lab, api, books):
    assert deploy(lab, api, books, usecase="diy", diy=True, daolab_roles={}, daolab_app="none",
                  daolab_verify={}, templates={"tb-01-xcp": "tpl-ubuntu2204-dao"}) == 0, \
        lab.stdout[-3000:]
    st = lab.state()
    [(name, vm)] = st["vms"].items()
    assert name == "daolab-r12-tb-01-xcp" and vm["other_config"] == {} and vm["ip"] == "10.30.0.100"
    assert st["units"] == {} and not lab.calls("pktgen")
    assert "data0" not in yaml.safe_load(seed(vm, "network-config"))["ethernets"]


def test_a_manual_run_takes_its_addresses_and_calls_no_api(lab, api, books):
    with_traffic(lab, pktgen="rx == tx")
    assert deploy(lab, api, books, reservation_id=0,
                  manual_ips={"sink": "10.30.0.190", "tgen": "10.30.0.191"}) == 0, lab.stdout[-3000:]
    assert api["calls"] == []
    assert lab.state()["vms"]["daolab-r0-sink"]["ip"] == "10.30.0.190"


# ---- B-84: probe.yml ---------------------------------------------------------------------

def test_probe_runs_verify_against_the_recorded_addresses(lab):
    with_traffic(lab, pktgen="rx == tx")
    vms = [{"role": "sink", "name": "daolab-r12-sink", "ip": "10.30.0.100"},
           {"role": "tgen", "name": "daolab-r12-tgen", "ip": "10.30.0.101"},
           {"role": "vpp", "name": None, "ip": "10.20.0.1"}]
    assert lab.run("probe.yml", daolab_roles=VPP_ROLES,
                   daolab_verify=VPP_VERIFY, daolab_vms=vms, daolab_vm_connection="local") == 0, \
        lab.stdout[-2000:]
    assert ["pktgen", "-t", "10.65.0.37", "--rate", "10mpps"] in lab.calls("pktgen")
    assert lab.state()["vms"] == {}                                    # read-only


def test_a_failing_probe_fails(lab):
    with_traffic(lab, pktgen="rx 0")
    vms = [{"role": "tgen", "name": "daolab-r12-tgen", "ip": "10.30.0.101"}]
    assert lab.run("probe.yml", daolab_roles=VPP_ROLES,
                   daolab_verify=VPP_VERIFY, daolab_vms=vms, daolab_vm_connection="local") != 0


# ---- B-81: the DPU apps run Akshay's runbook playbooks (apps/<app>/) ----------------------

def app_run(lab, books, playbook, **over):
    ev = {"usecase": "vpp", "daolab_roles": VPP_ROLES, "allow_destructive_changes": True,
          "allow_launch": True, "allow_cleanup": True, "daolab_otel_collector": "",
          **books.vars}
    ev.update(over)
    return lab.run(playbook, **ev)


def board(lab, installed=(), procs=()):
    """The DPU: what is installed and running. Its resting state, nginx-tls.service, is always
    installed - running unless an app holds the port."""
    st = lab.state()
    st["installed"], st["procs"] = list(installed), list(procs)
    st["units"].setdefault("nginx-tls.service", "inactive" if procs else "active")
    lab.set(st)


def vpp_deploy(lab, books, **over):
    """deploy.yml for vpp with VMs off: play 0, ebf_set, the app, telemetry."""
    ev = {"daolab_app": "dao-vpp", "daolab_deploy_vms": False, "hw_class": "",
          "daolab_api_url": "http://127.0.0.1:1", "daolab_internal_secret": "x",
          "reservation_id": 0, **over}
    return app_run(lab, books, "deploy.yml", **ev)


@pytest.mark.parametrize("installed,running,port,steps", [
    (False, False, "rvu_nicpf", ["03_install", "04_configure_02", "08_prepare_04",
                                 "09_configure_04", "10_verify_04"]),          # board at rest
    (True, False, "rvu_nicpf", ["04_configure_02", "08_prepare_04", "09_configure_04",
                                "10_verify_04"]),                              # installed already
    (True, False, "vfio-pci", ["04_configure_02", "10_verify_04"]),            # died after 09
    (True, True, "vfio-pci", ["04_configure_02"]),                             # redeploy: VPP up
])
def test_vpp_deploy_runs_only_the_runbook_steps_the_board_needs(lab, books, installed, running,
                                                                port, steps):
    board(lab, installed=["vpp"] if installed else [], procs=["vpp_main"] if running else [])
    books.port_on(port)
    assert vpp_deploy(lab, books) == 0, lab.stdout[-3000:]
    assert books.ran() == steps
    assert "vpp_main" in lab.state()["procs"]
    assert lab.state()["units"]["daolab-app-exporter.service"] == "active"


def test_vpp_deploy_without_sign_off_touches_nothing(lab, books):
    board(lab, installed=["vpp"])
    assert vpp_deploy(lab, books, allow_destructive_changes=False) != 0
    assert "Set DAOLAB_ALLOW_DESTRUCTIVE=true" in lab.stdout
    assert books.ran() == []


def test_a_running_vpp_needs_no_sign_off_to_redeploy(lab, books):
    board(lab, installed=["vpp"], procs=["vpp_main"])
    books.port_on("vfio-pci")
    assert vpp_deploy(lab, books, allow_destructive_changes=False) == 0, lab.stdout[-2000:]


def test_vpp_cleanup_gives_the_board_back(lab, books):
    board(lab, installed=["vpp"], procs=["vpp_main"])
    books.port_on("vfio-pci")
    assert _cleanup(lab, books, "dao-vpp") == 0, lab.stdout[-2000:]
    assert books.ran() == ["11_cleanup_04"]
    assert "vpp_main" not in lab.state()["procs"]
    assert ["systemctl", "start", "nginx-tls.service"] in lab.calls("systemctl")


def _cleanup(lab, books, app, **over):
    wrapper = lab.dir / f"cleanup-{app}.yml"
    wrapper.write_text(yaml.safe_dump([
        {"hosts": "localhost", "gather_facts": False, "tasks": [
            {"ansible.builtin.import_tasks": os.path.join(REPO, "playbooks", "tasks", "resolve.yml")},
            {"ansible.builtin.set_fact": {"daolab_playbooks": os.path.join(REPO, "playbooks")}}]},
        {"ansible.builtin.import_playbook": os.path.join(REPO, "playbooks", "apps", app,
                                                          "cleanup.yml")}]))
    return lab.run(str(wrapper), allow_destructive_changes=True, allow_cleanup=True,
                   daolab_roles=VPP_ROLES, **{**books.vars, **over})


def test_vpp_cleanup_of_a_board_at_rest_only_makes_sure_nginx_runs(lab, books):
    board(lab, installed=["vpp"])
    assert _cleanup(lab, books, "dao-vpp") == 0, lab.stdout[-2000:]
    assert books.ran() == []
    assert ["systemctl", "start", "nginx-tls.service"] in lab.calls("systemctl")


@pytest.mark.parametrize("built,running,steps", [
    (False, False, ["01_build", "02_launch_verify"]),
    (True, False, ["02_launch_verify"]),
    (True, True, []),
])
def test_smartnic_deploy_builds_and_launches_only_when_needed(lab, books, built, running, steps):
    if built:
        books.binary.write_text("#!/bin/sh\n")
    board(lab, procs=["dao-smart-nic"] if running else [])
    assert vpp_deploy(lab, books, daolab_app="dao-smartnic", usecase="smartnic",
                      daolab_roles={"snapp": {"on": "dpu", "app": "dao-smartnic"}}) == 0, \
        lab.stdout[-3000:]
    assert books.ran() == steps
    assert "dao-smart-nic" in lab.state()["procs"]
    restore = books.vars["restore_before"]
    assert os.path.exists(restore) == (not running)          # runbook step 10 before a launch


def test_smartnic_cleanup_runs_the_runbook_cleanup(lab, books):
    board(lab, procs=["dao-smart-nic"])
    assert _cleanup(lab, books, "dao-smartnic") == 0, lab.stdout[-2000:]
    assert books.ran() == ["03_cleanup"] and "dao-smart-nic" not in lab.state()["procs"]


def test_smartnic_cleanup_gives_back_the_six_512mb_hugepages(lab, books):
    """The launch reserves six 512 MB pages; the runbook cleanup never released them."""
    d = Path(books.vars["daolab_sysfs"]) / "kernel" / "mm" / "hugepages" / "hugepages-524288kB"
    d.mkdir(parents=True)
    (d / "nr_hugepages").write_text("6\n")
    board(lab, procs=["dao-smart-nic"])
    assert _cleanup(lab, books, "dao-smartnic") == 0, lab.stdout[-2000:]
    assert (d / "nr_hugepages").read_text().strip() == "2"          # nginx-tls keeps its pages
    assert "step: release_hugepages" in lab.stdout


def test_cleanup_removes_a_hugepage_file_nothing_maps_and_keeps_one_in_use(lab, books, tmp_path):
    """VPP left e_cpt_engine<pid>map_0 on the hugetlbfs mount (2026-11-14): its page cannot be
    released while the file exists. A file a live process maps is kept."""
    huge = tmp_path / "hugepages"
    huge.mkdir()
    (huge / "e_cpt_engine82558map_0").write_text("x")
    held = huge / "held_map_0"
    held.write_text("x")
    keeper = subprocess.Popen(["python3", "-c", f"import mmap,time;f=open({str(held)!r},'r+b');"
                               "m=mmap.mmap(f.fileno(),0);time.sleep(120)"])
    try:
        time.sleep(0.5)
        board(lab)
        assert _cleanup(lab, books, "dao-smartnic", daolab_hugetlbfs=str(huge)) == 0, lab.stdout[-2000:]
    finally:
        keeper.kill()
    assert sorted(p.name for p in huge.iterdir()) == ["held_map_0"]
    assert "removed: " in lab.stdout and "in use: " in lab.stdout


def test_smartnic_cleanup_leaves_hugepages_at_the_baseline_alone(lab, books):
    d = Path(books.vars["daolab_sysfs"]) / "kernel" / "mm" / "hugepages" / "hugepages-524288kB"
    d.mkdir(parents=True)
    (d / "nr_hugepages").write_text("2\n")
    board(lab)
    assert _cleanup(lab, books, "dao-smartnic") == 0, lab.stdout[-2000:]
    assert "step: release_hugepages" in lab.stdout
    assert (d / "nr_hugepages").read_text() == "2\n"                 # not rewritten


def test_cleanup_gives_nginx_tls_its_pages_back_when_none_are_left(lab, books):
    """2026-11-17: below two 512 MB pages nginx-tls's CPT engine dies at start (rte_errno=12)."""
    d = Path(books.vars["daolab_sysfs"]) / "kernel" / "mm" / "hugepages" / "hugepages-524288kB"
    d.mkdir(parents=True)
    (d / "nr_hugepages").write_text("0\n")
    board(lab, procs=["vpp_main"])
    assert _cleanup(lab, books, "dao-vpp") == 0, lab.stdout[-2000:]
    assert (d / "nr_hugepages").read_text().strip() == "2"


def test_cleanup_clears_engine_files_on_every_hugetlbfs_mount(lab, books, tmp_path):
    """openssl-engine-dpdk-cn10k.sh mounts /mnt/huge next to /dev/hugepages."""
    a, b = tmp_path / "dev-hugepages", tmp_path / "mnt-huge"
    for d in (a, b):
        d.mkdir()
        (d / "e_cpt_engine100532map_0").write_text("x")
    board(lab, procs=["vpp_main"])
    assert _cleanup(lab, books, "dao-vpp", daolab_hugetlbfs=f"{a} {b}") == 0, lab.stdout[-2000:]
    assert list(a.iterdir()) == [] and list(b.iterdir()) == []


def test_vpp_cleanup_removes_the_hugepage_file_vpp_left(lab, books, tmp_path):
    huge = tmp_path / "hugepages"
    huge.mkdir()
    (huge / "e_cpt_engine82558map_0").write_text("x")
    board(lab, procs=["vpp_main"])
    assert _cleanup(lab, books, "dao-vpp", daolab_hugetlbfs=str(huge)) == 0, lab.stdout[-2000:]
    assert list(huge.iterdir()) == []


REST_NGINX = """worker_processes 1;
http {
    server {
        listen 443 ssl default_server;
        location /test/ {
            proxy_pass http://10.68.0.194;
        }
    }
}
"""
TLS_ROLES = {"proxy": {"on": "dpu", "app": "nginx-tls", "upstream": "backend"},
             "backend": {"on": "tg_host", "vm": "tpl-ubuntu2204-dao", "install": ["http-server"],
                         "connect": "mgmt"}}


def _tls(lab):
    conf = lab.dir / "async_nginx.conf"
    conf.write_text(REST_NGINX)
    return conf, {"nginx_tls_conf": str(conf), "nginx_tls_manage_crypto": False,
                  "nginx_tls_check": False}


def test_tls_proxy_deploy_keeps_nginx_tls_running(lab, books):
    board(lab)
    conf, tv = _tls(lab)
    assert vpp_deploy(lab, books, daolab_app="nginx-tls", usecase="tls-proxy-nginx",
                      daolab_roles={"proxy": {"on": "dpu", "app": "nginx-tls"}}, **tv) == 0, \
        lab.stdout[-2000:]
    assert ["systemctl", "start", "nginx-tls.service"] in lab.calls("systemctl")
    assert "--app nginx" in (lab.dir / "daolab-app-exporter.service").read_text()
    assert conf.read_text() == REST_NGINX                # no upstream role: resting backend


def test_tls_proxy_points_nginx_at_the_reservations_backend_and_cleanup_restores_it(lab, books):
    """DAO_Setups TLS_Proxy_ansible Setup 2: /test/ goes to the backend VM over mgmt."""
    board(lab)
    conf, tv = _tls(lab)
    assert app_run(lab, books, "deploy.yml", daolab_app="nginx-tls", usecase="tls-proxy-nginx",
                   daolab_roles=TLS_ROLES, daolab_deploy_vms=False, hw_class="",
                   daolab_api_url="http://127.0.0.1:1", daolab_internal_secret="x",
                   reservation_id=0, daolab_ips={"backend": "10.68.1.7"}, **tv) == 0, \
        lab.stdout[-2000:]
    assert "proxy_pass http://10.68.1.7;" in conf.read_text()
    assert (lab.dir / "async_nginx.conf.daolab-rest").read_text() == REST_NGINX
    assert "step: backend backend 10.68.1.7" in lab.stdout
    assert _cleanup(lab, books, "nginx-tls", **tv) == 0, lab.stdout[-2000:]
    assert conf.read_text() == REST_NGINX
    starts = [c for c in lab.calls("systemctl") if c[:2] == ["systemctl", "start"]]
    assert starts[-1] == ["systemctl", "start", "nginx-tls.service"]
    assert not (lab.dir / "async_nginx.conf.daolab-rest").exists()


def test_tls_proxy_cleanup_keeps_a_hand_edit_of_the_resting_config(lab, books):
    """The saved copy goes with each cleanup, so the next deploy saves the config as it is then
    (here hand-edited between reservations) and its cleanup puts that back, not the older one."""
    board(lab)
    conf, tv = _tls(lab)
    run = dict(daolab_app="nginx-tls", usecase="tls-proxy-nginx", daolab_roles=TLS_ROLES,
               daolab_deploy_vms=False, hw_class="", daolab_api_url="http://127.0.0.1:1",
               daolab_internal_secret="x", reservation_id=0, daolab_ips={"backend": "10.68.1.7"},
               **tv)
    assert app_run(lab, books, "deploy.yml", **run) == 0, lab.stdout[-2000:]
    assert _cleanup(lab, books, "nginx-tls", **tv) == 0, lab.stdout[-2000:]
    edited = REST_NGINX.replace("10.68.0.194", "10.68.0.195")
    conf.write_text(edited)
    assert app_run(lab, books, "deploy.yml", **run) == 0, lab.stdout[-2000:]
    assert "proxy_pass http://10.68.1.7;" in conf.read_text()
    assert _cleanup(lab, books, "nginx-tls", **tv) == 0, lab.stdout[-2000:]
    assert conf.read_text() == edited
    assert not (lab.dir / "async_nginx.conf.daolab-rest").exists()


def test_tls_proxy_deploy_gives_the_engine_its_hugepages(lab, books):
    board(lab)
    conf, tv = _tls(lab)
    nr = _hugepages(lab, 0)
    assert vpp_deploy(lab, books, daolab_app="nginx-tls", usecase="tls-proxy-nginx",
                      daolab_roles=TLS_ROLES, daolab_sysfs=str(lab.dir / "sys"), **tv) == 0, \
        lab.stdout[-2000:]
    assert nr.read_text().strip() == "2"


def test_a_board_without_a_personality_marker_is_assumed_to_match(lab, books):
    board(lab, installed=["vpp"], procs=["vpp_main"])
    books.port_on("vfio-pci")
    assert vpp_deploy(lab, books, hw_class="sdp-pf1-vf8",
                      ebf_marker=str(lab.dir / "no-marker")) == 0, lab.stdout[-2000:]
    assert "personality is not tracked yet" in lab.stdout


# ---- deploy access: the `lab` login (playbooks/roles/dpu_access) ---------------------------

KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAlice alice@laptop"


def access_play(lab, tasks_from="main", **over):
    play = [{"hosts": "dpu-01", "gather_facts": False, "tasks": [
        {"ansible.builtin.include_role": {"name": "dpu_access", "tasks_from": tasks_from}}]}]
    path = lab.dir / f"access-{tasks_from}.yml"
    path.write_text(yaml.safe_dump(play))
    ev = {"dpu_access_root": str(lab.dir / "root"), "ansible_become": False,
          "daolab_access_expires": "2026-10-17", **over}
    return lab.run(str(path), **ev)


def lab_user(lab):
    return lab.state()["users"]["lab"]


def root(lab, path):
    return lab.dir / "root" / path.lstrip("/")


def test_deploy_access_with_a_key(lab):
    assert access_play(lab, ssh_pubkey=KEY) == 0, lab.stdout[-2000:]
    u = lab_user(lab)
    assert (u["locked"], u["password"], u["expires"]) == (True, None, "2026-10-17")
    assert root(lab, "/etc/daolab/authorized_keys/lab").read_text() == KEY + "\n"
    assert root(lab, "/etc/sudoers.d/90-daolab-lab").read_text() == "lab ALL=(ALL) NOPASSWD:ALL\n"
    conf = root(lab, "/etc/ssh/sshd_config.d/10-daolab-lab.conf").read_text()
    assert "Match User lab" in conf and "PasswordAuthentication yes" in conf
    assert f"AuthorizedKeysFile {root(lab, '/etc/daolab/authorized_keys')}/%u" in conf


def test_deploy_access_with_a_generated_password(lab):
    assert access_play(lab, ssh_pubkey="", daolab_access_password="s3cretPassw0rd16") == 0, \
        lab.stdout[-2000:]
    u = lab_user(lab)
    assert (u["locked"], u["password"]) == (False, "s3cretPassw0rd16")
    assert root(lab, "/etc/daolab/authorized_keys/lab").read_text() == ""
    assert "s3cretPassw0rd16" not in lab.stdout                         # no_log


def test_deploy_access_twice_reports_no_change(lab):
    access_play(lab, ssh_pubkey=KEY)
    assert access_play(lab, ssh_pubkey=KEY) == 0
    recap = [l for l in lab.stdout.splitlines() if " : ok=" in l]
    assert all("changed=0" in l for l in recap), recap


def test_revoke_kills_sessions_and_shuts_every_door(lab):
    access_play(lab, ssh_pubkey="", daolab_access_password="s3cretPassw0rd16")
    st = lab.state()
    st["lab_procs"] = 4
    lab.set(st)
    assert access_play(lab, tasks_from="revoke") == 0, lab.stdout[-2000:]
    u = lab_user(lab)
    assert u["locked"] is True and u["expires"] == "0"
    assert u["password"] not in (None, "s3cretPassw0rd16") and len(u["password"]) == 32
    assert lab.state()["lab_procs"] == 0
    assert root(lab, "/etc/daolab/authorized_keys/lab").read_text() == ""


def test_revoke_without_the_login_is_harmless(lab):
    assert access_play(lab, tasks_from="revoke") == 0, lab.stdout[-2000:]
    assert "lab" not in lab.state().get("users", {})


SSHD = shutil.which("sshd") or ("/usr/sbin/sshd" if os.path.exists("/usr/sbin/sshd") else None)


@pytest.mark.skipif(SSHD is None, reason="sshd not installed")
def test_the_access_drop_in_opens_lab_only(lab, tmp_path):
    access_play(lab, ssh_pubkey=KEY)
    dropin = root(lab, "/etc/ssh/sshd_config.d/10-daolab-lab.conf")
    key = tmp_path / "hostkey"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    main = tmp_path / "sshd_config"
    main.write_text(f"Include {dropin}\nHostKey {key}\nPasswordAuthentication no\n")

    def eff(user):
        p = subprocess.run([SSHD, "-T", "-f", str(main), "-C", f"user={user},host=x,addr=10.0.0.9"],
                           capture_output=True, text=True)
        if p.returncode != 0:
            pytest.skip(p.stderr[:200])
        return dict(line.split(" ", 1) for line in p.stdout.splitlines() if " " in line)

    lab_cfg, root_cfg = eff("lab"), eff("root")
    assert lab_cfg["passwordauthentication"] == "yes"
    assert lab_cfg["authorizedkeysfile"].endswith("/etc/daolab/authorized_keys/%u")
    assert root_cfg["passwordauthentication"] == "no"                  # the board's own policy
    assert root_cfg["authorizedkeysfile"] != lab_cfg["authorizedkeysfile"]


# ---- B-82: cleanup.yml -------------------------------------------------------------------

def cleanup(lab, books, **over):
    ev = {"daolab_app": "none", "daolab_roles": VPP_ROLES, "allow_destructive_changes": True,
          "allow_cleanup": True, "dpu_access_root": str(lab.dir / "root"), **books.vars}
    ev.update(over)
    return lab.run("cleanup.yml", **ev)


def test_cleanup_revokes_access_first_and_destroys_the_vms(lab, books):
    access_play(lab, ssh_pubkey=KEY)
    st = dirty(lab.state())
    st["units"].pop("daolab-app-dao-vpp.service")
    lab.set(st)
    assert cleanup(lab, books) == 0, lab.stdout[-2000:]
    st = lab.state()
    assert st["vms"] == {} and sorted(st["assignable"]) == sorted(E810_VFS + SDP_VFS)
    assert st["lab_procs"] == 0 and lab_user(lab)["expires"] == "0"
    names = [l for l in lab.stdout.splitlines() if l.startswith("TASK [")]
    assert names.index(next(n for n in names if "terminate-user" in n)) < \
        names.index(next(n for n in names if "destroy_vms" in n))     # access ends first
    st["pingable"] = []
    lab.set(st)
    assert lab.run("verify_clean.yml") == 0 and lab.output() == []


def test_cleanup_runs_the_apps_runbook_cleanup(lab, books):
    board(lab, installed=["vpp"], procs=["vpp_main"])
    books.port_on("vfio-pci")
    assert cleanup(lab, books, daolab_app="dao-vpp") == 0, lab.stdout[-2000:]
    assert books.ran() == ["11_cleanup_04"] and "vpp_main" not in lab.state()["procs"]


def test_cleanup_is_safe_on_a_clean_testbed(lab, books):
    before = lab.state()
    assert cleanup(lab, books) == 0, lab.stdout[-2000:]
    assert lab.state()["vms"] == before["vms"]
    assert not [c for c in lab.calls("daolab-xo") if c[1] == "destroy"]


def test_verify_clean_sees_an_app_process_left_running(lab):
    board(lab, procs=["vpp_main"])
    assert lab.run("verify_clean.yml") == 0
    assert lab.output() == ["dpu_app:vpp"]


def test_deploy_gives_the_owner_the_lab_login(lab, api, books):
    with_traffic(lab, pktgen="rx == tx")
    assert deploy(lab, api, books, ssh_pubkey=KEY,
                  dpu_access_root=str(lab.dir / "root")) == 0, lab.stdout[-3000:]
    assert root(lab, "/etc/daolab/authorized_keys/lab").read_text() == KEY + "\n"
    assert lab_user(lab)["locked"] is True


def test_a_password_deploy_reaches_the_vms_too(lab, api, books):
    with_traffic(lab, pktgen="rx == tx")
    assert deploy(lab, api, books, ssh_pubkey="", daolab_access_password="Pw0rdPw0rdPw0rd1",
                  dpu_access_root=str(lab.dir / "root")) == 0, lab.stdout[-3000:]
    assert lab_user(lab)["password"] == "Pw0rdPw0rdPw0rd1"
    ud = yaml.safe_load(seed(lab.state()["vms"]["daolab-r12-sink"], "user-data"))
    owner = next(u for u in ud["users"] if u["name"] == "alice")
    m = SHA512_CRYPT.fullmatch(owner["passwd"])
    assert m and _rehash("Pw0rdPw0rdPw0rd1", m.group(1)) == owner["passwd"], \
        "passwd is not the SHA-512 crypt hash of the password"
    assert "plain_text_passwd" not in owner and owner["lock_passwd"] is False
    assert owner["ssh_authorized_keys"] == [] and ud["ssh_pwauth"] is True


RESULT_DUMP_CALLBACK = '''
import json
from ansible.plugins.callback import CallbackBase


class CallbackModule(CallbackBase):
    """Every task result as one JSON line: what ansible-runner keeps in job_events."""
    CALLBACK_VERSION = 2.0
    CALLBACK_TYPE = "stdout"
    CALLBACK_NAME = "resultdump"

    def _dump(self, result, *a, **kw):
        self._display.display("RESULT " + json.dumps({"task": result.task_name,
                                                      "res": result._result}, default=str))

    v2_runner_on_ok = v2_runner_on_failed = v2_runner_on_skipped = _dump
    v2_runner_item_on_ok = v2_runner_item_on_failed = v2_runner_item_on_skipped = _dump
'''


def test_a_password_deploy_puts_no_trace_of_the_password_in_task_results(lab, api, books, monkeypatch):
    """AUD-06: ansible-runner keeps every task result (artifacts/<run>/job_events), so no task may
    return the password, nor the base64 user-data that carries it. A stdout callback prints those
    same results; daolab_no_log is left at its production default."""
    plugins = lab.dir / "callback_plugins"
    plugins.mkdir()
    (plugins / "resultdump.py").write_text(RESULT_DUMP_CALLBACK)
    monkeypatch.setenv("ANSIBLE_CALLBACK_PLUGINS", str(plugins))
    monkeypatch.setenv("ANSIBLE_STDOUT_CALLBACK", "resultdump")
    with_traffic(lab, pktgen="rx == tx")
    pw = "Pw0rdPw0rdPw0rd2"
    assert deploy(lab, api, books, ssh_pubkey="", daolab_access_password=pw,
                  dpu_access_root=str(lab.dir / "root"), daolab_no_log=True) == 0, lab.stdout[-3000:]
    b64 = lab.state()["vms"]["daolab-r12-sink"]["xenstore"]["vm-data/daolab/user-data"]
    decoded = base64.b64decode(b64).decode()
    assert SHA512_CRYPT.search(decoded) and pw not in decoded, \
        "the seed must carry the password's hash, not the password"
    results = [l for l in lab.stdout.splitlines() if l.startswith("RESULT ")]
    assert any('"task": "host_vm : render the seed"' in l for l in results), "the callback did not run"
    assert pw not in lab.stdout
    assert b64 not in lab.stdout, "the base64 user-data (with the password) is in a task result"


# ---- a password booking's VMs get a SHA-512 crypt hash, never the password ----------------
# The seed travels base64 through xenstore (readable from the dom0) and stays on the VM in
# /var/lib/cloud/instance/, so it carries `passwd: "$6$..."` (cloud-init's users module), made
# on the controller with `openssl passwd -6 -stdin`. The DPU's chpasswd is unchanged.

import re                                                         # noqa: E402

SHA512_CRYPT = re.compile(r"\$6\$([./0-9A-Za-z]{1,16})\$[./0-9A-Za-z]{86}")
HASH_TASK = "host_vm : the owner's password as a SHA-512 crypt hash, made on the controller"
# BASE (d026ee6)'s rendering of the sink's user-data for test_deploy_vpp_end_to_end's key booking
KEY_BOOKING_SINK_USER_DATA = (
    '#cloud-config\n'
    '# daolab-r12-sink \u2014 rendered by playbooks/roles/host_vm (B-80)\n'
    'hostname: daolab-r12-sink\n'
    'ssh_pwauth: false\n'
    'users:\n'
    '  - name: alice\n'
    '    shell: /bin/bash\n'
    '    sudo: ALL=(ALL) NOPASSWD:ALL\n'
    '    ssh_authorized_keys: ["ssh-ed25519 AAAAalice alice@laptop"]\n'
    '  - name: daolab\n'
    '    shell: /bin/bash\n'
    '    sudo: ALL=(ALL) NOPASSWD:ALL\n'
    '    ssh_authorized_keys: ["ssh-ed25519 AAAAdaolab daolab@engine"]\n'
    'packages: ["iperf3"]\n'
    'runcmd:\n'
    '  - [sh, -c, "test -s /etc/daolab/otelcol.yaml && systemctl enable --now daolab-otel || true"]\n')


def _rehash(pw, salt):
    """openssl's SHA-512 crypt of `pw` with `salt` (the password on stdin, as the role does)."""
    return subprocess.run(["openssl", "passwd", "-6", "-salt", salt, "-stdin"], input=pw + "\n",
                          capture_output=True, text=True, check=True).stdout.strip()


def _ed25519_pub(seed_byte, comment):
    """A real-shaped ed25519 public key line (68 base64 characters, as ssh-keygen writes)."""
    blob = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + bytes([seed_byte] * 32)
    return f"ssh-ed25519 {base64.b64encode(blob).decode()} {comment}"


def _dump_results(lab, monkeypatch):
    """Print every task result as a RESULT line: what ansible-runner keeps in job_events."""
    plugins = lab.dir / "callback_plugins"
    plugins.mkdir()
    (plugins / "resultdump.py").write_text(RESULT_DUMP_CALLBACK)
    monkeypatch.setenv("ANSIBLE_CALLBACK_PLUGINS", str(plugins))
    monkeypatch.setenv("ANSIBLE_STDOUT_CALLBACK", "resultdump")


def test_a_password_deploy_gives_the_vms_a_sha512_hash_and_never_the_password(lab, api, books,
                                                                             monkeypatch):
    _dump_results(lab, monkeypatch)
    with_traffic(lab, pktgen="rx == tx")
    pw = "VmPwCanary7Qx2Zt"
    # daolab_no_log off (deploy()'s default here): the most a run can ever print
    assert deploy(lab, api, books, ssh_pubkey="", daolab_access_password=pw,
                  dpu_access_root=str(lab.dir / "root")) == 0, lab.stdout[-3000:]
    assert lab_user(lab)["password"] == pw                       # the DPU side: chpasswd, as before
    vms = lab.state()["vms"]
    hashes = set()
    for name, vm in vms.items():
        text = seed(vm, "user-data")
        assert "plain_text_passwd" not in text, name
        owner = next(u for u in yaml.safe_load(text)["users"] if u["name"] == "alice")
        assert owner["lock_passwd"] is False, name
        m = SHA512_CRYPT.fullmatch(owner["passwd"])
        assert m, f"{name}: passwd is not a SHA-512 crypt hash"
        assert f"    passwd: {json.dumps(owner['passwd'])}\n" in text, "the hash is not JSON-quoted"
        assert _rehash(pw, m.group(1)) == owner["passwd"], f"{name}: not a hash of the password"
        hashes.add(owner["passwd"])
        for key, value in vm["xenstore"].items():
            assert pw not in value, (name, key)
            if key.startswith("vm-data/daolab/"):
                assert pw not in base64.b64decode(value).decode(), (name, key)
    assert sorted(vms) == ["daolab-r12-sink", "daolab-r12-tgen"] and len(hashes) == 1, \
        "one hash per deploy, shared by every VM"
    assert pw not in lab.stdout
    # nothing the run left on disk has it, but the run's input (extravars.json, the runner's 0600
    # password file in production) and the fake DPU, whose chpasswd records the `lab` login
    st = lab.state()
    st["users"]["lab"]["password"] = None
    assert pw not in json.dumps(st)
    by_design = {lab.dir / "extravars.json", lab.state_path}
    hits = [str(p) for p in lab.dir.rglob("*")
            if p.is_file() and p not in by_design and pw.encode() in p.read_bytes()]
    assert hits == [], f"the password was left in: {hits}"


def test_a_key_booking_renders_the_same_user_data_as_before(lab, api, books):
    with_traffic(lab, pktgen="tx 1000 rx 1000: rx == tx")
    assert deploy(lab, api, books) == 0, lab.stdout[-3000:]
    text = seed(lab.state()["vms"]["daolab-r12-sink"], "user-data")
    assert text == KEY_BOOKING_SINK_USER_DATA
    assert "passwd" not in text


def test_the_hash_task_hides_its_result_even_with_daolab_no_log_off(lab, api, books, monkeypatch):
    _dump_results(lab, monkeypatch)
    with_traffic(lab, pktgen="rx == tx")
    pw = "VmPwCanary8Rk3Wn"
    assert deploy(lab, api, books, ssh_pubkey="", daolab_access_password=pw,
                  dpu_access_root=str(lab.dir / "root"), daolab_no_log=False) == 0, lab.stdout[-3000:]
    lines = [l for l in lab.stdout.splitlines()
             if l.startswith("RESULT ") and json.loads(l[len("RESULT "):])["task"] == HASH_TASK]
    assert len(lines) == 1, "the hash task did not run exactly once"
    res = json.loads(lines[0][len("RESULT "):])["res"]
    assert res.get("censored") and "stdout" not in res and "$6$" not in lines[0]
    the_hash = yaml.safe_load(seed(lab.state()["vms"]["daolab-r12-sink"], "user-data"))
    the_hash = next(u for u in the_hash["users"] if u["name"] == "alice")["passwd"]
    assert the_hash not in lab.stdout and pw not in lab.stdout


def test_the_largest_hashed_seed_fits_xenstore_with_room_to_spare(lab, api, books):
    """The TLS host mode's backend (http-server: the longest runcmd), a password booking whose
    owner also has a key, the service key, a 5-digit reservation: still >= 150 bytes under the
    2048-byte xenstore value limit (host_vm_xenstore_max)."""
    with_traffic(lab, pktgen="rx == tx")
    roles = {"backend": {"on": "tg_host", "vm": "tpl-ubuntu2204-dao", "install": ["http-server"],
                         "connect": "mgmt"}}
    assert deploy(lab, api, books, reservation_id=12345, usecase="tls-proxy-nginx-host",
                  daolab_app="none", daolab_roles=roles,
                  daolab_verify={"from": "backend", "cmd": "pktgen -t {backend_ip}",
                                 "expect": "rx == tx"},
                  ssh_pubkey=_ed25519_pub(0x5A, "alice@alice-thinkpad-x1-carbon"),
                  host_vm_control_pubkey=_ed25519_pub(0xC3, "daolab@daolab-engine-01"),
                  daolab_access_password="VmPwCanary9Lm4Ys",
                  dpu_access_root=str(lab.dir / "root")) == 0, lab.stdout[-3000:]
    vm = lab.state()["vms"]["daolab-r12345-backend"]
    text = seed(vm, "user-data")
    assert '    passwd: "$6$' in text and "/var/www/html/test" in text
    sizes = {k: len(v) for k, v in vm["xenstore"].items()}
    assert max(sizes.values()) == sizes["vm-data/daolab/user-data"]
    assert 2048 - sizes["vm-data/daolab/user-data"] >= 150, sizes


# ---- DAOLAB_DEPLOY_VMS off: nothing reaches the XCP-ng host -------------------------------

def test_without_vms_verify_cleanup_and_reconcile_never_touch_the_dom0(lab, books):
    st = dirty(clean_state())                         # a VM exists, but VMs are off
    st["units"].pop("daolab-app-dao-vpp.service")
    st["lab_procs"] = 0
    lab.set(st)
    assert lab.run("verify_clean.yml", daolab_deploy_vms=False) == 0, lab.stdout[-2000:]
    assert lab.output() == []                         # only the DPU was checked
    assert cleanup(lab, books, daolab_deploy_vms=False) == 0, lab.stdout[-2000:]
    assert lab.run("reconcile.yml", daolab_deploy_vms=False, daolab_app="none",
                   **books.vars) == 0, lab.stdout[-2000:]
    assert not lab.calls("xe") and not lab.calls("xl") and not lab.calls("daolab-xo")
    assert "daolab-r12-sink" in lab.state()["vms"]    # untouched


# ---- B-85: bringup.yml -------------------------------------------------------------------

def test_bringup_lists_everything_missing(lab):
    assert lab.run("bringup.yml", daolab_bringup_root=str(lab.dir / "root"),
                   ansible_become=False, hw_class="sdp-pf1-vf8") != 0
    assert "not ready yet" in lab.stdout
    assert "dpu-01: missing: nginx-tls.service" in lab.stdout
    assert "tb-01-xcp: host_vars/tb-01-xcp.yml: sr_uuid" not in lab.stdout   # inventory says ''
    assert "tb-01-xcp: missing template" not in lab.stdout             # the fake has it
    # the marker is written even while other things are missing
    assert (lab.dir / "root" / "etc" / "daolab" / "hw_class").read_text() == "sdp-pf1-vf8\n"


def test_bringup_of_a_ready_board_passes_and_keeps_an_existing_marker(lab):
    st = lab.state()
    st["installed"] = ["dpdk-devbind.py"]
    st["units"]["nginx-tls.service"] = "active"
    lab.set(st)
    marker = lab.dir / "root" / "etc" / "daolab" / "hw_class"
    marker.parent.mkdir(parents=True)
    marker.write_text("vf-only\n")
    rc = lab.run("bringup.yml", daolab_bringup_root=str(lab.dir / "root"), ansible_become=False,
                 hw_class="sdp-pf1-vf8", daolab_deploy_vms=False)
    missing = [l for l in lab.stdout.splitlines() if l.strip().startswith("- dpu-01")]
    # this machine has no /home/dao-test or Marvell repo: only those may be reported
    assert all("dao-test" in l or "Marvell" in l for l in missing), missing
    assert marker.read_text() == "vf-only\n"                     # never overwritten
    assert rc == (0 if not missing else 2)


def test_deployed_keys_stop_working_at_the_end_of_the_slot(lab):
    """Every key line carries sshd's expiry-time = end_at, in the DPU's local time, so key
    logins end at the end of the slot even if no cleanup runs (checked by hand against a real
    sshd: an expired expiry-time is "Refused by key options")."""
    import time as _t
    end = 1792148400                                                    # 2026-10-15T15:00:00Z
    assert access_play(lab, ssh_pubkey=KEY, daolab_access_until=end) == 0, lab.stdout[-2000:]
    local = _t.strftime("%Y%m%d%H%M", _t.localtime(end))
    assert root(lab, "/etc/daolab/authorized_keys/lab").read_text() == \
        f'expiry-time="{local}" {KEY}\n'


def _fake_exporter(lab, up):
    exp = lab.dir / "fake-exporter"
    exp.write_text(f"#!/bin/sh\necho '# TYPE vpp_up gauge'\necho 'vpp_up {up}'\n")
    exp.chmod(0o755)
    return str(exp)


@pytest.mark.parametrize("up,rc_ok", [(1, True), (0, False)])
def test_probe_without_vms_asks_the_dpu_app(lab, up, rc_ok):
    rc = lab.run("probe.yml", daolab_roles=VPP_ROLES, daolab_verify=VPP_VERIFY,
                 daolab_deploy_vms=False, daolab_app="dao-vpp", ansible_become=False,
                 app_exporter_bin=_fake_exporter(lab, up))
    assert (rc == 0) is rc_ok, lab.stdout[-2000:]
    assert not lab.calls("pktgen")                                      # no VM to verify from


def test_taking_the_port_first_pins_its_override_so_the_runbook_cleanup_can_restore_it(lab, books):
    """xeon3-oct-112 after a reboot: the live port is on rvu_nicpf with no override. 08 saves
    the override as found, and 11 only restores "override=rvu_nicpf" - so it is pinned first."""
    board(lab, installed=["vpp"])
    assert books.override() == "(null)"
    assert vpp_deploy(lab, books) == 0, lab.stdout[-3000:]
    assert books.override() == "rvu_nicpf"
    assert books.ran() == ["04_configure_02", "08_prepare_04", "09_configure_04", "10_verify_04"]


def test_a_running_vpp_leaves_the_override_alone(lab, books):
    board(lab, installed=["vpp"], procs=["vpp_main"])
    books.port_on("vfio-pci")
    assert vpp_deploy(lab, books) == 0, lab.stdout[-2000:]
    assert books.override() == "(null)"


def test_a_drop_in_sshd_rejects_is_removed_again(lab):
    st = lab.state()
    st["sshd_broken"] = True
    lab.set(st)
    assert access_play(lab, ssh_pubkey=KEY) != 0
    assert "sshd -t rejected the lab drop-in; it was removed" in lab.stdout
    assert not root(lab, "/etc/ssh/sshd_config.d/10-daolab-lab.conf").exists()


# ---- found on xeon3-oct-112 --------------------------------------------------------------

def test_a_running_vpp_is_seen_by_its_real_process_name_vpp_main(lab, books):
    """VPP names its main thread vpp_main: `pgrep -x vpp` missed it, so every retry started
    another VPP on the real board."""
    board(lab, installed=["vpp"], procs=["vpp_main"])
    books.port_on("vfio-pci")
    assert vpp_deploy(lab, books) == 0, lab.stdout[-2000:]
    assert books.ran() == ["04_configure_02"]                       # no second VPP started
    assert "running=True" in lab.stdout


def test_verify_clean_reports_a_vpp_main_left_running(lab):
    board(lab, procs=["vpp_main"])
    assert lab.run("verify_clean.yml") == 0
    assert lab.output() == ["dpu_app:vpp"]


def test_ansible_cfg_keeps_pipelining_off():
    """vppctl exits 1 without output under pipelining (stdin at EOF -> early quit)."""
    import configparser
    cfg = configparser.ConfigParser()
    cfg.read(os.path.join(REPO, "playbooks", "ansible.cfg"))
    assert cfg["ssh_connection"].getboolean("pipelining") is False


# ---- B-96: a DPU-only deploy has a functional gate (mistakes.md I10, P3) ------------------

def test_a_dpu_only_vpp_deploy_checks_eth0_is_up_with_its_address(lab, api, books):
    assert deploy(lab, api, books, daolab_deploy_vms=False) == 0, lab.stdout[-3000:]
    assert "VPP eth0 is up with 10.65.0.192/24" in lab.stdout
    assert ["vppctl", "-s", "/run/vpp/cli.sock", "show", "interface", "address"] in lab.calls("vppctl")


def test_a_dpu_only_vpp_deploy_fails_when_eth0_is_down(lab, api, books):
    st = lab.state()
    st["vpp_ifaddr"] = "eth0 (dn):\nlocal0 (dn):"
    lab.set(st)
    assert deploy(lab, api, books, daolab_deploy_vms=False) != 0
    assert "VPP is running but its live port is not ready" in lab.stdout


def test_a_dpu_only_vpp_deploy_fails_when_eth0_has_no_address(lab, api, books):
    st = lab.state()
    st["vpp_ifaddr"] = "eth0 (up):\nlocal0 (dn):"
    lab.set(st)
    assert deploy(lab, api, books, daolab_deploy_vms=False) != 0
    assert "expected 'eth0 (up)' with L3 10.65.0.192/24" in lab.stdout



# ---- B-95 (mistakes.md I9, P2): parsed verify checks; the VM agent's httpcheck targets ------

PARSED = {"from": "tgen", "cmd": "pktgen -t {sink_ip}",
          "match": r"tx (?P<tx>\d+) rx (?P<rx>\d+)", "expect": {"tx": "== 1000", "rx": ">= 1000"}}


def test_parsed_verify_passes_on_the_right_numbers(lab, api, books):
    with_traffic(lab, pktgen="run 7: tx 1000 rx 1000")
    assert deploy(lab, api, books, daolab_verify=PARSED) == 0, lab.stdout[-3000:]
    assert "verify ok: rx = 1000 (>= 1000)" in lab.stdout


def test_parsed_verify_names_the_number_that_is_wrong(lab, api, books):
    with_traffic(lab, pktgen="tx 1000 rx 3 (rx 1000 expected)")   # a stray 1000 cannot pass it
    assert deploy(lab, api, books, daolab_verify=PARSED) != 0
    assert "verify failed: rx = 3, expected >= 1000" in lab.stdout


def test_verify_fails_on_a_nonzero_exit_even_with_the_right_text(lab, api, books):
    with_traffic(lab, pktgen="tx 1000 rx 1000")
    v = {**PARSED, "cmd": "pktgen -t {sink_ip}; exit 3"}
    assert deploy(lab, api, books, daolab_verify=v) != 0
    assert "verify failed: `pktgen -t 10.65.0.37; exit 3` exited 3" in lab.stdout


def test_verify_says_when_the_output_does_not_match(lab, api, books):
    with_traffic(lab, pktgen="connection refused")
    assert deploy(lab, api, books, daolab_verify=PARSED) != 0
    assert "does not match" in lab.stdout and "connection refused" in lab.stdout


def test_httpcheck_urls_reach_the_vm_agent_with_data_plane_addresses(lab, api, books):
    (lab.dir / "otelcol-contrib").write_text("#!/bin/sh\n")         # "installed" on the DPU
    roles = {**VPP_ROLES, "tgen": {**VPP_ROLES["tgen"], "httpcheck": ["https://{vpp_ip}/"]}}
    with_traffic(lab, pktgen="rx == tx")
    assert deploy(lab, api, books, daolab_roles=roles, daolab_otel_collector="otel.lab:4317",
                  otel_agent_bin=str(lab.dir / "otelcol-contrib"),
                  otel_agent_config=str(lab.dir / "{{ inventory_hostname }}.yaml"),
                  otel_agent_unit_dir=str(lab.dir)) == 0, lab.stdout[-3000:]
    tgen = yaml.safe_load((lab.dir / "daolab-r12-tgen.yaml").read_text())
    assert tgen["receivers"]["httpcheck"]["targets"][0]["endpoint"] == "https://10.65.0.192/"
    assert "httpcheck" in tgen["service"]["pipelines"]["metrics"]["receivers"]
    sink = yaml.safe_load((lab.dir / "daolab-r12-sink.yaml").read_text())
    assert "httpcheck" not in sink["receivers"]                     # only the role that asks


# ---- tls-proxy-nginx-host: nginx terminates TLS in software in a VM (roles/vm_tls_proxy) ------

from service import catalog as _catalog                          # noqa: E402

KEY_CANARY = "DAOLAB-CANARY-PRIVATE-KEY-BYTES-5e1d"
PAYLOAD_SIZES = {"100B": 100, "1KB": 1024, "100KB": 102400, "1MB": 1048576, "4MB": 4194304}

# The proxy VM's tools, as one fake (the VM is the test machine: daolab_vm_connection=local).
# Each call is logged to $FAKELAB_LOG like fakelab's, so the order of nginx -t, the restart
# (fakelab's systemctl) and the readiness curl can be read back. openssl writes KEY_CANARY into
# the key AND prints it, like a chatty tool: only no_log keeps it out of the playbook output.
VM_TOOLS = r'''#!{python}
import json, os, sys
name, args = os.path.basename(sys.argv[0]), sys.argv[1:]
with open(os.environ["FAKELAB_LOG"], "a") as fh:
    fh.write(json.dumps([name] + args) + "\n")
with open({cfg!r}) as fh:
    cfg = json.load(fh)
if name == "cloud-init":
    sys.exit(cfg.get("cloud_init_rc", 0))
if name == "nginx" and args == ["-v"]:
    sys.stderr.write("nginx version: nginx/1.18.0 (Ubuntu)\n")
    sys.exit(0)
if name == "nginx" and args == ["-t"]:
    sys.stderr.write("nginx: configuration file /etc/nginx/nginx.conf test is successful\n")
    sys.exit(0)
if name == "openssl" and args[:2] == ["req", "-x509"]:
    pem = "-----BEGIN PRIVATE KEY-----\n{canary}\n-----END PRIVATE KEY-----\n"
    with open(args[args.index("-keyout") + 1], "w") as fh:
        fh.write(pem)
    with open(args[args.index("-out") + 1], "w") as fh:
        fh.write("-----BEGIN CERTIFICATE-----\nfake\n-----END CERTIFICATE-----\n")
    sys.stderr.write(pem)
    sys.exit(0)
if name == "curl":
    fmt, url = args[args.index("-w") + 1], args[-1]
    if "/test/" in url:                          # verify, from the client VM, through the proxy
        code, size = "200", {sizes!r}[url.rsplit("/", 1)[1].split(".")[0]]
    else:                                        # the proxy's own readiness check
        code, size = cfg.get("local_code", "200"), 24
    out = fmt.replace("%{{http_code}}", code).replace("%{{size_download}}", str(size))
    sys.stdout.write(out.replace("\\n", "\n"))
    sys.exit(0)
sys.exit(2)
'''

UBUNTU_NGINX_CONF = """user www-data;
worker_processes auto;
pid /run/nginx.pid;
events {
    worker_connections 768;
}
http {
    include /etc/nginx/sites-enabled/*;
}
"""
UBUNTU_DEFAULT_SITE = """server {
    listen 80 default_server;
    listen [::]:80 default_server;
    # SSL configuration
    # listen 443 ssl default_server;
    # listen [::]:443 ssl default_server;
    root /var/www/html;
}
"""


def _shipped(name):
    ucs, errors = _catalog.load_usecases(os.path.join(REPO, "usecases"))
    assert errors == []
    return {u["name"]: u for u in ucs}[name]


def _proxy_vm(lab, **cfg):
    """The proxy VM's side of the fake lab: its tools (on PATH too, for verify's bare `curl`),
    the distro's nginx.conf and default site, and nginx already running (apt starts it)."""
    (lab.dir / "vm-tools.json").write_text(json.dumps(cfg))
    tool = VM_TOOLS.format(python=sys.executable, cfg=str(lab.dir / "vm-tools.json"),
                           canary=KEY_CANARY, sizes=PAYLOAD_SIZES)
    for name in ("cloud-init", "nginx", "openssl", "curl"):
        path = lab.bindir / name
        path.write_text(tool)
        path.chmod(0o755)
    etc = lab.dir / "vm-nginx"
    (etc / "sites-enabled").mkdir(parents=True, exist_ok=True)
    (etc / "nginx.conf").write_text(UBUNTU_NGINX_CONF)
    (etc / "sites-enabled" / "default").write_text(UBUNTU_DEFAULT_SITE)
    (lab.dir / "nginx-error.log").write_text("2026/12/21 10:00:00 [emerg] 1#1: bind() to 0.0.0.0:443 failed\n")
    st = lab.state()
    st["units"]["nginx.service"] = "active"
    lab.set(st)
    return etc


def _proxy_vars(lab, **over):
    """Every path and tool of roles/vm_tls_proxy, pointed into tmp_path and at the fakes."""
    etc = lab.dir / "vm-nginx"
    v = {"vm_tls_proxy_wait_cmd": f"{lab.bindir / 'cloud-init'} status --wait",
         "vm_tls_proxy_nginx": str(lab.bindir / "nginx"),
         "vm_tls_proxy_openssl": str(lab.bindir / "openssl"),
         "vm_tls_proxy_curl": str(lab.bindir / "curl"),
         "vm_tls_proxy_dir": str(etc),
         "vm_tls_proxy_nginx_conf": str(etc / "nginx.conf"),
         "vm_tls_proxy_site": str(etc / "sites-enabled" / "daolab-tls.conf"),
         "vm_tls_proxy_default_site": str(etc / "sites-enabled" / "default"),
         "vm_tls_proxy_cert": str(etc / "daolab-tls.crt"),
         "vm_tls_proxy_key": str(etc / "daolab-tls.key"),
         "vm_tls_proxy_error_log": str(lab.dir / "nginx-error.log"),
         "vm_tls_proxy_ready_delay": 0}
    v.update(over)
    return v


def host_deploy(lab, api, books, **over):
    """deploy.yml for tls-proxy-nginx-host, the shipped YAML's roles and verify, VMs on."""
    uc = _shipped("tls-proxy-nginx-host")
    return deploy(lab, api, books, usecase="tls-proxy-nginx-host", daolab_app="none",
                  daolab_roles=uc["roles"], daolab_verify=uc["verify"],
                  **{**_proxy_vars(lab), **over})


def _with_collector(lab):
    (lab.dir / "otelcol-contrib").write_text("#!/bin/sh\n")         # "installed" already
    return {"daolab_otel_collector": "10.10.1.111:4317",
            "otel_agent_bin": str(lab.dir / "otelcol-contrib"),
            "otel_agent_config": str(lab.dir / "{{ inventory_hostname }}.yaml"),
            "otel_agent_unit_dir": str(lab.dir)}


def _curl_urls(lab):
    return [c[-1] for c in lab.calls("curl")]


def test_host_mode_deploy_runs_the_tls_proxy_in_its_vm(lab, api, books):
    etc = _proxy_vm(lab)
    assert host_deploy(lab, api, books, **_with_collector(lab)) == 0, lab.stdout[-3000:]
    assert "step: tls_proxy_vm" in lab.stdout
    st = lab.state()
    assert sorted(st["vms"]) == ["daolab-r12-backend", "daolab-r12-client", "daolab-r12-proxy"]
    proxy = st["vms"]["daolab-r12-proxy"]
    assert yaml.safe_load(seed(proxy, "user-data"))["packages"] == ["nginx"]
    assert yaml.safe_load(seed(proxy, "network-config"))["ethernets"]["data0"]["addresses"] == \
        ["10.65.0.38/24"]
    # the site: TLS on 443 with the certificate, /test/ to the backend VM's management lease
    backend_ip = api["leases"][(12, "backend")]
    site = (etc / "sites-enabled" / "daolab-tls.conf").read_text()
    assert "listen 443 ssl default_server;" in site
    assert f"ssl_certificate {etc / 'daolab-tls.crt'};" in site
    assert f"ssl_certificate_key {etc / 'daolab-tls.key'};" in site
    assert f"proxy_pass http://{backend_ip};" in site
    assert 'return 200 "daolab tls proxy (host)\\n";' in site
    assert "ssl_protocols" not in site and "ssl_ciphers" not in site       # nginx's defaults
    conf = (etc / "nginx.conf").read_text()
    assert "worker_processes 1;" in conf and "worker_processes auto;" not in conf
    assert (etc / "sites-enabled" / "default").exists()                   # Ubuntu's: port 80 only
    # the certificate: RSA-2048, self-signed for the proxy's data-plane address; the key private
    [cert_call] = lab.calls("openssl")
    assert cert_call[1:5] == ["req", "-x509", "-newkey", "rsa:2048"]
    assert "-nodes" in cert_call and cert_call[cert_call.index("-days") + 1] == "30"
    assert cert_call[cert_call.index("-subj") + 1] == "/CN=10.65.0.38"
    assert stat.S_IMODE((etc / "daolab-tls.key").stat().st_mode) == 0o600
    assert stat.S_IMODE((etc / "daolab-tls.crt").stat().st_mode) == 0o644
    # nginx -t, then the restart, then readiness on the proxy's own `/`
    log = [c for c in lab.calls() if c[0] in ("nginx", "systemctl", "curl")]
    syntax = log.index(["nginx", "-t"])
    restart = log.index(["systemctl", "restart", "nginx"])
    ready = max(i for i, c in enumerate(log) if c[0] == "curl" and c[-1] == "https://127.0.0.1:443/")
    assert syntax < restart < ready
    assert ["systemctl", "enable", "nginx"] in lab.calls("systemctl")
    # {proxy_ip} is the proxy VM's E810 VF: in verify (all five payloads) and in the httpcheck
    assert sorted(u for u in _curl_urls(lab) if "/test/" in u) == \
        sorted(f"https://10.65.0.38/test/{f}.html" for f in PAYLOAD_SIZES)
    client = yaml.safe_load((lab.dir / "daolab-r12-client.yaml").read_text())
    assert [x["endpoint"] for x in client["receivers"]["httpcheck"]["targets"]] == \
        ["https://10.65.0.38/test/1KB.html"]
    # no DPU app and no DPU role: nginx-tls is neither stopped nor started, the proxy's address
    # is its own lease
    assert not [c for c in lab.calls("systemctl") if "nginx-tls.service" in c]
    posted = {b["role"]: b["ip"] for p, _, b in api["calls"] if p == "/internal/vm-ip"}
    assert posted == {role: api["leases"][(12, role)] for role in ("backend", "client", "proxy")}


def test_host_mode_deploy_twice_makes_the_certificate_once_and_restarts_nothing(lab, api, books):
    _proxy_vm(lab)
    assert host_deploy(lab, api, books) == 0, lab.stdout[-3000:]
    restarts = lab.calls("systemctl").count(["systemctl", "restart", "nginx"])
    assert restarts == 1
    assert host_deploy(lab, api, books) == 0, lab.stdout[-3000:]
    assert "step: tls_proxy_vm" in lab.stdout
    assert len(lab.calls("openssl")) == 1                       # creates: the certificate
    assert lab.calls("systemctl").count(["systemctl", "restart", "nginx"]) == restarts
    [recap] = [l for l in lab.stdout.splitlines() if l.startswith("daolab-r12-proxy ") and " : ok=" in l]
    assert "changed=0" in recap and "failed=0" in recap, recap


def test_host_mode_deploy_never_prints_the_private_key(lab, api, books):
    etc = _proxy_vm(lab)
    assert host_deploy(lab, api, books) == 0, lab.stdout[-3000:]    # daolab_no_log is off here
    assert KEY_CANARY in (etc / "daolab-tls.key").read_text()        # the fake really wrote it
    assert KEY_CANARY not in lab.stdout
    for path in lab.dir.rglob("*"):
        if path.is_file() and path.suffix in (".json", ".log", ".yaml", ".yml"):
            assert KEY_CANARY not in path.read_text(errors="replace"), path


def test_host_mode_without_nginx_installed_names_the_install_id(lab, api, books):
    _proxy_vm(lab)
    assert host_deploy(lab, api, books, vm_tls_proxy_nginx=str(lab.dir / "no-nginx")) != 0
    assert "nginx is not installed on daolab-r12-proxy" in lab.stdout
    assert "install id 'tls-proxy'" in lab.stdout
    assert not lab.calls("openssl")
    assert "TASK [verify : step: verify]" not in lab.stdout           # the deploy stopped there


def test_dpu_mode_deploy_never_reaches_the_host_mode_proxy_play(lab, api, books):
    """tls-proxy-nginx (DPU, CPT offload) is unchanged: nginx-tls on the DPU, no proxy VM, and
    {proxy_ip} is still the DPU's wire address in verify and in the client's httpcheck."""
    _proxy_vm(lab)
    board(lab)
    _, tv = _tls(lab)
    uc = _shipped("tls-proxy-nginx")
    assert deploy(lab, api, books, usecase="tls-proxy-nginx", daolab_app="nginx-tls",
                  daolab_roles=uc["roles"], daolab_verify=uc["verify"],
                  **_with_collector(lab), **tv) == 0, lab.stdout[-3000:]
    assert "step: tls_proxy_vm" not in lab.stdout
    assert not [l for l in lab.stdout.splitlines() if l.startswith("daolab-r12-proxy ")]
    assert sorted(lab.state()["vms"]) == ["daolab-r12-backend", "daolab-r12-client"]
    assert not lab.calls("openssl") and not lab.calls("nginx")
    assert ["systemctl", "start", "nginx-tls.service"] in lab.calls("systemctl")
    assert sorted(u for u in _curl_urls(lab) if "/test/" in u) == \
        sorted(f"https://10.65.0.190/test/{f}.html" for f in PAYLOAD_SIZES)
    client = yaml.safe_load((lab.dir / "daolab-r12-client.yaml").read_text())
    assert [x["endpoint"] for x in client["receivers"]["httpcheck"]["targets"]] == \
        ["https://10.65.0.190/test/1KB.html"]


def _proxy_role_play(lab, ips=None, roles=None):
    """roles/vm_tls_proxy alone, on dpu-01 (a local host here), with the facts play 0 leaves on
    localhost: the use case's roles, the leases, the data-plane addresses."""
    facts = {"daolab_roles": roles or _shipped("tls-proxy-nginx-host")["roles"],
             "daolab_ips": {"backend": "10.30.0.100", "client": "10.30.0.101",
                            "proxy": "10.30.0.102"} if ips is None else ips,
             "daolab_role_data_ips": {"backend": "", "client": "10.65.0.36", "proxy": "10.65.0.38"}}
    play = [{"hosts": "localhost", "gather_facts": False,
             "tasks": [{"ansible.builtin.set_fact": facts}]},
            {"hosts": "dpu-01", "gather_facts": False, "tasks": [
                {"ansible.builtin.include_role": {"name": "vm_tls_proxy"},
                 "vars": {"vm_tls_proxy_role": "proxy"}}]}]
    path = lab.dir / "proxy-wrapper.yml"
    path.write_text(yaml.safe_dump(play, sort_keys=False))
    return str(path)


def test_the_tls_proxy_without_an_upstream_address_says_so(lab):
    _proxy_vm(lab)
    assert lab.run(_proxy_role_play(lab, ips={"client": "10.30.0.101", "proxy": "10.30.0.102"}),
                   **_proxy_vars(lab)) != 0
    assert "role 'proxy' needs an upstream with a management address" in lab.stdout
    assert "backend has none" in lab.stdout
    assert not lab.calls("openssl") and not lab.calls("systemctl")


def test_the_tls_proxy_accepts_cloud_init_done_with_recoverable_errors(lab):
    _proxy_vm(lab, cloud_init_rc=2)
    assert lab.run(_proxy_role_play(lab), **_proxy_vars(lab)) == 0, lab.stdout[-3000:]
    assert "step: tls_proxy_vm" in lab.stdout


def test_the_tls_proxy_removes_a_default_site_that_also_listens_on_443(lab):
    etc = _proxy_vm(lab)
    (etc / "sites-enabled" / "default").write_text("server {\n    listen 443 ssl;\n}\n")
    assert lab.run(_proxy_role_play(lab), **_proxy_vars(lab)) == 0, lab.stdout[-3000:]
    assert not (etc / "sites-enabled" / "default").exists()


def test_the_tls_proxy_that_does_not_answer_shows_nginx_errors(lab):
    _proxy_vm(lab, local_code="000")
    assert lab.run(_proxy_role_play(lab), **_proxy_vars(lab, vm_tls_proxy_ready_retries=2)) != 0
    assert "does not answer 200 on https://127.0.0.1:443/" in lab.stdout
    assert "bind() to 0.0.0.0:443 failed" in lab.stdout                # the error log's tail
    assert lab.stdout.count("FAILED - RETRYING") == 2


# ---- ml-tvm-host: ResNet50 on the x86 CPU in a VM with ONNX Runtime (roles/vm_ml_cpu) --------

ML_PINS = ["onnxruntime==1.20.0", "numpy==1.26.4"]
ML_FILES = ("resnet50-v1-12.onnx", "resnet50_fp16_t08_b01-input.bin",
            "resnet50_fp16_t08_b01-output.bin")
ML_SMOKE_SRC = os.path.join(REPO, "playbooks", "files", "daolab-ml-cpu-smoke")

# The ML VM's tools, as one fake dispatched by its name, logged to $FAKELAB_LOG like fakelab's.
# `sys-python3 -m venv DIR` makes DIR/bin/{python,python3,pip} (copies of this fake); pip
# "installs" by writing the pinned versions to a state file, and the venv's python prints them
# back. `ml-smoke` stands in for daolab-ml-cpu-smoke (the real one needs ONNX Runtime). Never a
# bare `python3` on PATH: fakelab itself runs through `/usr/bin/env python3`.
ML_VM_TOOLS = r'''#!{python}
import json, os, shutil, sys
name, args = os.path.basename(sys.argv[0]), sys.argv[1:]
with open(os.environ["FAKELAB_LOG"], "a") as fh:
    fh.write(json.dumps([name] + args) + "\n")
with open({cfg!r}) as fh:
    cfg = json.load(fh)
state_path = {state!r}
state = json.load(open(state_path)) if os.path.exists(state_path) else {{}}
if name == "cloud-init":
    sys.exit(cfg.get("cloud_init_rc", 0))
if name == "sys-python3" and args[:2] == ["-m", "venv"]:
    if cfg.get("venv_rc", 0):
        sys.stdout.write("The virtual environment was not created successfully because ensurepip "
                         "is not available.\n")
        sys.exit(cfg["venv_rc"])
    bindir = os.path.join(args[2], "bin")
    os.makedirs(bindir, exist_ok=True)
    for tool in ("python", "python3", "pip"):
        shutil.copy(os.path.realpath(sys.argv[0]), os.path.join(bindir, tool))
        os.chmod(os.path.join(bindir, tool), 0o755)
    sys.exit(0)
if name in ("python", "python3") and args[:1] == ["-c"]:
    if "installed" not in state:
        sys.stderr.write("ModuleNotFoundError: No module named 'onnxruntime'\n")
        sys.exit(1)
    print(state["installed"])
    sys.exit(0)
if name == "pip" and args[:1] == ["install"]:
    if cfg.get("pip_rc", 0):
        sys.stderr.write("ERROR: Could not find a version that satisfies the requirement\n")
        sys.exit(cfg["pip_rc"])
    pins = dict(a.split("==") for a in args if "==" in a)
    state["installed"] = cfg.get("installs", pins["onnxruntime"] + " " + pins["numpy"])
    json.dump(state, open(state_path, "w"))
    sys.exit(0)
if name == "ml-smoke":
    print("Model: resnet50-v1-12.onnx (ONNX Runtime 1.20.0, CPU, 2 threads)")
    if cfg.get("smoke_ok", True):
        print("Top-5: [283, 281, 285, 760, 287] (reference [283, 281, 285, 760, 287])")
        print("Result: Success")
        print("daolab-ml-smoke: success=1")
        sys.exit(0)
    print("Top-5: [281, 283, 285, 760, 287] (reference [283, 281, 285, 760, 287])")
    print("Result: Failed (top-5 differs from the reference)")
    print("daolab-ml-smoke: success=0")
    sys.exit(1)
sys.exit(2)
'''


def _ml_vm(lab, **cfg):
    """The ML VM's side of the fake lab: its tools, and the three pinned downloads as local
    files (file:// URLs, so nothing touches the network). Returns {file name: sha256}."""
    import hashlib
    (lab.dir / "ml-tools.json").write_text(json.dumps(cfg))
    tool = ML_VM_TOOLS.format(python=sys.executable, cfg=str(lab.dir / "ml-tools.json"),
                              state=str(lab.dir / "ml-vm-state.json"))
    for name in ("cloud-init", "sys-python3", "ml-smoke"):
        path = lab.bindir / name
        path.write_text(tool)
        path.chmod(0o755)
    (lab.dir / "usr-local-bin").mkdir(exist_ok=True)              # the VM's /usr/local/bin
    src = lab.dir / "ml-src"
    src.mkdir(exist_ok=True)
    sums = {}
    for name in ML_FILES:
        body = f"fake {name}\n".encode()
        (src / name).write_bytes(body)
        sums[name] = hashlib.sha256(body).hexdigest()
    return sums


def _ml_vars(lab, sums, **over):
    """Every path, tool, URL and pin of roles/vm_ml_cpu, pointed into tmp_path and at the fakes."""
    import grp
    import pwd
    root, src = lab.dir / "opt-daolab-ml", lab.dir / "ml-src"
    v = {"vm_ml_cpu_wait_cmd": f"{lab.bindir / 'cloud-init'} status --wait",
         "vm_ml_cpu_python": str(lab.bindir / "sys-python3"),
         "vm_ml_cpu_dir": str(root),
         "vm_ml_cpu_owner": pwd.getpwuid(os.getuid()).pw_name,
         "vm_ml_cpu_group": grp.getgrgid(os.getgid()).gr_name,
         "vm_ml_cpu_model_url": f"file://{src}/resnet50-v1-12.onnx",
         "vm_ml_cpu_model_sha256": sums["resnet50-v1-12.onnx"],
         "vm_ml_cpu_ref_base": f"file://{src}/",
         "vm_ml_cpu_input_sha256": sums["resnet50_fp16_t08_b01-input.bin"],
         "vm_ml_cpu_output_sha256": sums["resnet50_fp16_t08_b01-output.bin"],
         "vm_ml_cpu_smoke_dest": str(lab.dir / "usr-local-bin" / "daolab-ml-cpu-smoke"),
         "vm_ml_cpu_smoke_run": str(lab.bindir / "ml-smoke"),
         "vm_ml_cpu_retry_delay": 0}
    v.update(over)
    return v


def ml_host_deploy(lab, api, books, sums, **over):
    """deploy.yml for ml-tvm-host: the shipped YAML's roles and verify (its command pointed at
    the fake smoke), VMs on, no DPU app and no hw_class, as the runner passes them."""
    uc = _shipped("ml-tvm-host")
    return deploy(lab, api, books, usecase="ml-tvm-host", daolab_app="none", hw_class="",
                  daolab_roles=uc["roles"],
                  daolab_verify={**uc["verify"], "cmd": str(lab.bindir / "ml-smoke")},
                  **{**_ml_vars(lab, sums), **over})


def _ml_root(lab):
    return lab.dir / "opt-daolab-ml"


def test_host_mode_ml_deploy_sets_up_onnxruntime_and_resnet50_in_its_vm(lab, api, books):
    sums = _ml_vm(lab)
    assert ml_host_deploy(lab, api, books, sums, **_with_collector(lab)) == 0, lab.stdout[-3000:]
    assert "step: ml_cpu_vm" in lab.stdout
    st = lab.state()
    assert sorted(st["vms"]) == ["daolab-r12-infer"]
    infer = st["vms"]["daolab-r12-infer"]
    assert yaml.safe_load(seed(infer, "user-data"))["packages"] == ["python3-venv"]
    # the venv from the system python, the two pins into it, nothing else from pip
    root = _ml_root(lab)
    assert ["sys-python3", "-m", "venv", str(root / "venv")] in lab.calls("sys-python3")
    [pip] = lab.calls("pip")
    assert pip[1] == "install" and pip[-2:] == ML_PINS
    # the three pinned files, world-readable, in a world-readable directory
    models = root / "models"
    assert sorted(p.name for p in models.iterdir()) == sorted(ML_FILES)
    for name in ML_FILES:
        assert (models / name).read_text() == f"fake {name}\n"
        assert stat.S_IMODE((models / name).stat().st_mode) == 0o644
    assert stat.S_IMODE(models.stat().st_mode) == 0o755
    assert stat.S_IMODE(root.stat().st_mode) == 0o755
    # the smoke, byte for byte, executable
    smoke = lab.dir / "usr-local-bin" / "daolab-ml-cpu-smoke"
    assert smoke.read_bytes() == Path(ML_SMOKE_SRC).read_bytes()
    assert stat.S_IMODE(smoke.stat().st_mode) == 0o755
    # readiness ran the smoke once in the role, then verify ran it once from the infer VM
    assert len(lab.calls("ml-smoke")) == 2
    assert "verify ok: success = 1" in lab.stdout
    # no DPU app, no TLS proxy play, the VM's address posted as its own lease
    assert "step: tls_proxy_vm" not in lab.stdout
    assert not [c for c in lab.calls("systemctl") if "nginx-tls.service" in c]
    posted = {b["role"]: b["ip"] for p, _, b in api["calls"] if p == "/internal/vm-ip"}
    assert posted == {"infer": api["leases"][(12, "infer")]}


def test_the_ml_play_runs_with_become_but_leaves_verify_unprivileged():
    """The ML VM is also verify's `from` host. A delegated task takes ansible_become from the
    delegated host's vars, so a host-level `ansible_become: true` would run verify's smoke
    through sudo; the play keyword `become: true` covers only the role."""
    with open(os.path.join(REPO, "playbooks", "deploy.yml"), encoding="utf-8") as fh:
        plays = yaml.safe_load(fh)
    [reach] = [p for p in plays if p.get("name") == "reach the ML CPU VMs through the service login"]
    [add] = reach["tasks"]
    assert add["ansible.builtin.add_host"]["groups"] == "r_ml_cpu_vms"
    assert "ansible_become" not in add["ansible.builtin.add_host"]
    assert "'ml-cpu'" in add["loop"]
    [ml] = [p for p in plays if p.get("name") == "ONNX Runtime and ResNet50 in its VM"]
    assert ml["hosts"] == "r_ml_cpu_vms" and ml["become"] is True and ml["any_errors_fatal"] is True
    names = [p.get("name") for p in plays]
    assert names.index("the TLS proxy in its VM (software TLS)") < names.index(ml["name"]) < \
        names.index("verify")


def test_host_mode_ml_deploy_twice_changes_nothing(lab, api, books):
    sums = _ml_vm(lab)
    assert ml_host_deploy(lab, api, books, sums) == 0, lab.stdout[-3000:]
    models = _ml_root(lab) / "models"
    before = {p.name: p.stat().st_mtime_ns for p in models.iterdir()}
    assert ml_host_deploy(lab, api, books, sums) == 0, lab.stdout[-3000:]
    assert "step: ml_cpu_vm" in lab.stdout
    assert len(lab.calls("pip")) == 1                             # the pins were already there
    assert len(lab.calls("sys-python3")) == 1                     # the venv was already there
    assert {p.name: p.stat().st_mtime_ns for p in models.iterdir()} == before
    [recap] = [l for l in lab.stdout.splitlines() if l.startswith("daolab-r12-infer ") and " : ok=" in l]
    assert "changed=0" in recap and "failed=0" in recap, recap


def test_pip_runs_again_when_the_venv_has_other_versions(lab, api, books):
    sums = _ml_vm(lab)
    (lab.dir / "ml-vm-state.json").write_text(json.dumps({"installed": "1.19.2 1.26.4"}))
    root = _ml_root(lab)
    (root / "venv" / "bin").mkdir(parents=True)
    for tool in ("python", "python3", "pip"):
        shutil.copy(lab.bindir / "sys-python3", root / "venv" / "bin" / tool)
    assert ml_host_deploy(lab, api, books, sums) == 0, lab.stdout[-3000:]
    [pip] = lab.calls("pip")
    assert pip[-2:] == ML_PINS
    assert json.loads((lab.dir / "ml-vm-state.json").read_text())["installed"] == "1.20.0 1.26.4"


def test_a_wrong_sha256_fails_the_deploy_and_names_the_file_and_the_pin(lab, api, books):
    sums = _ml_vm(lab)
    bad = "0" * 64
    assert ml_host_deploy(lab, api, books, sums, vm_ml_cpu_input_sha256=bad) != 0
    assert "resnet50_fp16_t08_b01-input.bin" in lab.stdout and f"sha256:{bad}" in lab.stdout
    assert "does not match its pinned sha256" in lab.stdout
    assert not (_ml_root(lab) / "models" / "resnet50_fp16_t08_b01-input.bin").exists()
    assert not lab.calls("ml-smoke")
    assert "TASK [verify : step: verify]" not in lab.stdout           # the deploy stopped there


def test_pip_that_cannot_install_the_pins_fails_after_its_retries(lab, api, books):
    sums = _ml_vm(lab, pip_rc=1)
    assert ml_host_deploy(lab, api, books, sums) != 0
    assert len(lab.calls("pip")) == 4                             # 1 + 3 retries
    assert "onnxruntime==1.20.0 numpy==1.26.4" in lab.stdout
    assert "Could not find a version" in lab.stdout
    assert not lab.calls("ml-smoke")


def test_pip_that_installs_other_versions_fails_the_deploy(lab, api, books):
    sums = _ml_vm(lab, installs="1.21.0 2.1.0")
    assert ml_host_deploy(lab, api, books, sums) != 0
    assert "1.21.0 2.1.0" in lab.stdout and "1.20.0 1.26.4" in lab.stdout
    assert not lab.calls("ml-smoke")


def test_a_failing_ml_smoke_fails_the_deploy_with_its_step_and_output(lab, api, books):
    sums = _ml_vm(lab, smoke_ok=False)
    assert ml_host_deploy(lab, api, books, sums) != 0
    assert "step: ml_cpu_vm" in lab.stdout
    assert "Result: Failed (top-5 differs from the reference)" in lab.stdout
    assert len(lab.calls("ml-smoke")) == 1
    assert "TASK [verify : step: verify]" not in lab.stdout


def test_without_python3_venv_the_deploy_names_the_install_id(lab, api, books):
    sums = _ml_vm(lab, venv_rc=1)
    assert ml_host_deploy(lab, api, books, sums) != 0
    assert "install id 'ml-cpu'" in lab.stdout
    assert "/var/log/cloud-init-output.log" in lab.stdout
    assert not lab.calls("pip")


def test_the_ml_vm_accepts_cloud_init_done_with_recoverable_errors(lab, api, books):
    sums = _ml_vm(lab, cloud_init_rc=2)
    assert ml_host_deploy(lab, api, books, sums) == 0, lab.stdout[-3000:]


def test_tls_host_mode_never_reaches_the_ml_play(lab, api, books):
    _proxy_vm(lab)
    assert host_deploy(lab, api, books) == 0, lab.stdout[-3000:]
    assert "step: ml_cpu_vm" not in lab.stdout
    assert not [l for l in lab.stdout.splitlines() if l.startswith("daolab-r12-infer ")]
