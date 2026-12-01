"""B-111a: the device profile's playbook side, run by real ansible-playbook on the fake lab.

  snapshot_capture.yml   daolab_profile_enabled off (the default): exactly today's output;
                         on: the report of a saved capture gains one last key, `profile`
                         (tasks/profile_capture.yml; null when it can't be recorded)
  profile_replay.yml     copies the profile file to the DPU (never templated, always removed),
                         runs daolab-profile.py --mode replay, writes its one JSON line to
                         daolab_output_file and fails unless the status is applied or skipped

Same harness as tests/test_playbooks_snapshot.py (local connection, fakes on PATH, path prefixes,
become off). The board is the fake sysfs of tests/dpu/test_profile.py. The script runs in its own
process here, so the fake kernel is a thread that answers the sysfs writes.
"""
import contextlib
import importlib.util
import json
import os
import subprocess
import threading

import pytest
import yaml

from tests.test_playbooks import ANSIBLE, REPO, Lab
from tests.test_playbooks_snapshot import (MISSING, Snap, _age_tool, _plays, _tasks,
                                           snapshot_tree)

_spec = importlib.util.spec_from_file_location(
    "daolab_profile_board", os.path.join(REPO, "tests", "dpu", "test_profile.py"))
_board = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_board)
Board, dev, prof, canonical_sha = _board.Board, _board.dev, _board.prof, _board.canonical_sha
ROLES, RPM_B, ML, SDP, CPT = (_board.ROLES, _board.RPM_B, _board.ML, _board.SDP, _board.CPT)

needs_ansible = pytest.mark.skipif(not ANSIBLE, reason="ansible-playbook not installed "
                                                       "(pip install -e .[ansible])")
HOST_VARS = os.path.join(REPO, "inventory", "host_vars", "dpu-01.yml")
REPORT_KEYS = ["status", "reason", "raw_bytes", "age_bytes", "age_sha256"]
REPLAY_KEYS = _board.REPLAY_KEYS
S_CANARY, NONCE_CANARY = _board.S_CANARY, _board.NONCE_CANARY


def host_vars():
    with open(HOST_VARS, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def inventory_vars():
    """What the DPU's real host_vars give the playbooks (the Lab inventory has none)."""
    hv = host_vars()
    return {k: hv[k] for k in ("bdf", "unsafe_roles", "unsafe_ids", "unsafe_drivers",
                               "replay_roles")}


@contextlib.contextmanager
def kernel(board):
    """The fake kernel for a script in another process: answers unbind and drivers_probe."""
    stop = threading.Event()
    probe = board.sys / "bus" / "pci" / "drivers_probe"

    def take(path):
        text = path.read_text()
        if text.endswith("\n"):
            path.write_text("")
            board.kernel(str(path), text)

    def loop():
        while not stop.wait(0.005):
            for unbind in board.drivers.glob("*/unbind"):
                take(unbind)
            take(probe)
    t = threading.Thread(target=loop, daemon=True)
    t.start()
    try:
        yield
    finally:
        stop.set()
        t.join(10)


class Prof:
    """The fake DPU of the snapshot tests plus the fake board, and the replay's inputs."""

    def __init__(self, lab):
        self.lab = lab
        self.snap = Snap(lab)
        self.board = Board(lab.dir / "board")
        self.src = lab.dir / "ctrl" / "profile.json"
        self.staging = self.snap.root / "var" / "lib" / "daolab" / "profile"
        self.marker = self.snap.root / "run" / "daolab" / "profile-applied"
        (self.snap.root / "run").mkdir()

    def vars(self):
        return {"daolab_sysfs": str(self.board.sys), "daolab_procfs": str(self.board.proc),
                "daolab_vfio_dir": str(self.board.vfio), "hw_class": "sdp-pf1-vf8",
                "daolab_roles": {}, "daolab_verify": {},
                **inventory_vars()}

    def capture(self, **over):
        return self.snap.capture(**{**self.vars(), **over})

    def replay(self, profile=None, raw=None, **over):
        self.src.write_text(json.dumps(profile) if raw is None else raw)
        ev = {**self.vars(), "daolab_profile_file": str(self.src),
              "allow_destructive_changes": True}
        with kernel(self.board):
            return self.snap._run("profile_replay.yml", ev, over)

    def staged(self):
        return os.listdir(self.staging) if self.staging.exists() else []


@pytest.fixture
def lab(tmp_path):
    return Lab(tmp_path)


@pytest.fixture
def p(lab):
    return Prof(lab)


@pytest.fixture
def sealed(p, tmp_path):
    """A home worth saving, real age, and a throwaway recipient."""
    p.snap.plant()
    p.snap.link_age()
    keygen = _age_tool("DAOLAB_AGE_KEYGEN_BIN", "age-keygen")
    ident = tmp_path / "owner-of-s.txt"
    subprocess.run([keygen, "-o", str(ident)], check=True, capture_output=True)
    return subprocess.run([keygen, "-y", str(ident)], check=True, capture_output=True,
                          text=True).stdout.strip()


# ---- the inventory (Q-ROLES, Q2) ---------------------------------------------------------------

def test_the_inventory_names_the_roles_and_the_unsafe_lists():
    hv = host_vars()
    assert {k: v for k, v in hv["bdf"].items() if isinstance(v, str)} == ROLES
    assert hv["bdf"]["ml"] == "0000:00:10.0" and hv["bdf"]["pem"] == "0001:00:10.0"
    assert hv["unsafe_roles"] == ["sdp_pf", "pem"]
    assert hv["unsafe_ids"] == ["177d:a065", "177d:a06c"]
    assert hv["unsafe_drivers"] == ["rvu_af"]
    assert hv["replay_roles"] == {"vpp": ["rpm_pf_b"], "smartnic": ["rpm_pf_a"],
                                  "ml-tvm": ["ml"]}


def test_the_replay_roles_are_the_devices_the_runbooks_take():
    """Q2: a role may be replayed only under the use case whose own cleanup gives it back."""
    def load(*parts):
        with open(os.path.join(REPO, *parts), encoding="utf-8") as fh:
            return yaml.safe_load(fh)
    bdf = host_vars()["bdf"]
    assert bdf["rpm_pf_b"] == load("VPP_ansible", "group_vars", "all.yml")["pci_live_port"]
    assert bdf["rpm_pf_a"] == load("dao-smartnic", "dao_smart_nic_ansible_direct", "group_vars",
                                   "all.yml")["smartnic_pf"]


def test_no_inventory_or_playbook_default_turns_the_profile_on():
    """Q1: B-111b enables it together with the controller's parser."""
    def hits(*where):
        out = subprocess.run(["git", "grep", "-nE", r"daolab_profile_enabled['\"]?\s*[:=]",
                              "--", *where], cwd=REPO, capture_output=True, text=True)
        return out.stdout.splitlines()
    assert hits("inventory", "playbooks") == []
    [hit] = hits("service")                  # B-111b: only the runner, snapshot-enabled only
    assert hit.startswith("service/runner.py:") and '"snapshot_enabled"' in hit


# ---- capture ----------------------------------------------------------------------------------

@needs_ansible
@pytest.mark.requires_age
@pytest.mark.parametrize("flag", [MISSING, False], ids=["missing", "false"])
def test_profile_disabled_leaves_the_capture_output_unchanged(p, sealed, flag):
    before = p.board.snapshot()
    assert p.capture(daolab_snapshot_recipient=sealed, daolab_profile_enabled=flag) == 0, \
        p.lab.stdout[-3000:]
    assert list(p.lab.output()) == REPORT_KEYS and p.lab.output()["status"] == "saved"
    assert "device profile" not in p.lab.stdout.replace("TASK [the device profile", "")
    assert p.board.snapshot() == before


@needs_ansible
@pytest.mark.requires_age
def test_profile_enabled_adds_the_profile_to_a_saved_report(p, sealed):
    p.board.bind(RPM_B, "vfio-pci")
    before = p.board.snapshot()
    assert p.capture(daolab_snapshot_recipient=sealed, daolab_profile_enabled=True) == 0, \
        p.lab.stdout[-3000:]
    report = p.lab.output()
    assert list(report) == [*REPORT_KEYS, "profile"] and report["status"] == "saved"
    profile = report["profile"]
    assert list(profile) == ["schema", "hw_class", "usecase", "devices", "hugepages", "vf_counts"]
    assert (profile["hw_class"], profile["usecase"]) == ("sdp-pf1-vf8", "vpp")
    assert [(d["role"], d["driver"]) for d in profile["devices"]] == [
        ("cpt_pf", "rvu_cptpf"), ("ml", ""), ("rpm_pf_a", "rvu_nicpf"), ("rpm_pf_b", "vfio-pci")]
    assert profile["hugepages"] == {"2048": 0, "524288": 2}
    assert profile["vf_counts"]["cpt_pf"] == 24
    assert p.board.snapshot() == before                   # read-only
    assert p.snap.fetch_to.exists() and os.listdir(p.snap.capdir) == []


@needs_ansible
@pytest.mark.requires_age
@pytest.mark.parametrize("planted", [S_CANARY, NONCE_CANARY], ids=["s", "nonce"])
def test_a_profile_that_cannot_be_recorded_keeps_the_save(p, sealed, planted):
    """Q6, with the canary (rule 8): text planted in the board's files reaches nothing."""
    (p.board.devices / ML / "device").write_text(planted + "\n")
    assert p.capture(daolab_snapshot_recipient=sealed, daolab_profile_enabled=True) == 0, \
        p.lab.stdout[-3000:]
    report = p.lab.output()
    assert list(report) == [*REPORT_KEYS, "profile"]
    assert report["status"] == "saved" and report["profile"] is None
    assert p.snap.fetch_to.exists()
    assert "device profile not recorded" in p.lab.stdout
    assert planted not in p.lab.stdout and planted not in json.dumps(report)


@needs_ansible
def test_an_empty_home_has_no_profile_even_when_enabled(p):
    assert p.capture(daolab_profile_enabled=True) == 0, p.lab.stdout[-3000:]
    assert list(p.lab.output()) == REPORT_KEYS and p.lab.output()["status"] == "empty"


def test_the_profile_is_recorded_after_the_fetch_and_before_the_report():
    [block] = [t for play in _plays("snapshot_capture.yml") for t in play["tasks"]
               if "block" in t]
    names = [t["name"] for t in block["block"]]
    hook = [i for i, t in enumerate(block["block"])
            if t.get("ansible.builtin.include_tasks") == "tasks/profile_capture.yml"]
    assert len(hook) == 1 and hook[0] > names.index("step: fetch_snapshot")
    assert [t["name"] for t in block["always"]][-1] == "the report for the runner"


# ---- replay -----------------------------------------------------------------------------------

@needs_ansible
def test_replay_binds_reads_back_and_reports_one_line(p):
    profile = prof(dev("cpt_pf", "rvu_cptpf"), dev("rpm_pf_b", "vfio-pci"),
                   hugepages={"2048": 0, "524288": 4})
    assert p.replay(profile) == 0, p.lab.stdout[-3000:]
    doc = p.lab.output()
    assert list(doc) == REPLAY_KEYS
    assert doc == {"status": "applied", "reason": "ok", "bound": 1, "unsafe": 0, "skipped": 1,
                   "mismatch": 0}
    assert p.board.driver(RPM_B) == "vfio-pci" and p.board.nr() == 4
    assert p.marker.read_text() == canonical_sha(profile) + "\n"
    assert p.staged() == []                                # the copy on the DPU is gone
    assert RPM_B not in p.lab.stdout


@needs_ansible
def test_replay_of_another_use_case_is_skipped(p):
    before = p.board.snapshot()
    assert p.replay(prof(dev("rpm_pf_b", "vfio-pci")), usecase="smartnic") == 0, \
        p.lab.stdout[-3000:]
    assert (p.lab.output()["status"], p.lab.output()["reason"]) == ("skipped", "usecase_differs")
    assert p.board.snapshot() == before and not p.marker.exists() and p.staged() == []


@needs_ansible
def test_replay_of_a_role_the_use_case_does_not_own_changes_nothing(p):
    before = p.board.snapshot()
    profile = prof(dev("rpm_pf_b", "vfio-pci"), usecase="tls-proxy-nginx")
    assert p.replay(profile, usecase="tls-proxy-nginx") == 0, p.lab.stdout[-3000:]
    assert p.lab.output()["skipped"] == 1 and p.board.snapshot() == before


@needs_ansible
def test_replay_never_touches_an_unsafe_device_and_fails(p):
    before = p.board.snapshot()
    assert p.replay(prof(dev("sdp_pf", "vfio-pci"))) != 0
    assert p.lab.output()["reason"] == "unsafe_device" and p.lab.output()["unsafe"] == 1
    assert "profile replay: partial (unsafe_device)" in p.lab.stdout
    assert p.board.snapshot() == before and not p.marker.exists() and p.staged() == []


@needs_ansible
def test_replay_without_recorded_hugepages_fails_closed(p):
    before = p.board.snapshot()
    assert p.replay(prof(dev("rpm_pf_b", "vfio-pci"), hugepages={})) != 0
    assert (p.lab.output()["status"], p.lab.output()["reason"]) == ("refused",
                                                                    "hugepages_missing")
    assert p.board.snapshot() == before


@needs_ansible
def test_replay_needs_the_owners_sign_off(p):
    before = p.board.snapshot()
    for over in ({"allow_destructive_changes": False}, {"allow_destructive_changes": MISSING}):
        assert p.replay(prof(dev("rpm_pf_b", "vfio-pci")), **over) != 0
        assert "profile replay: needs the owner's sign-off" in p.lab.stdout
        assert not p.lab.out_path.exists() and not p.staging.exists()
    assert p.board.snapshot() == before


@needs_ansible
@pytest.mark.parametrize("over", [
    {"daolab_profile_file": MISSING}, {"daolab_profile_file": "relative.json"},
    {"daolab_profile_file": "/tmp/../etc/x.json"}, {"usecase": "../x"},
    {"bdf": {"rpm_pf_b": "0002:04:00.0; true"}}, {"bdf": MISSING},
    {"unsafe_drivers": MISSING}, {"unsafe_roles": ["$(true)"]},
    {"replay_roles": {"vpp": ["-x"]}}, {"daolab_hugepages_baseline": "x"},
], ids=["no-file", "relative", "dotdot", "usecase", "bdf-shape", "no-bdf", "no-unsafe-drivers",
        "unsafe-role-shape", "replay-role-shape", "baseline"])
def test_bad_inputs_never_reach_the_dpu(p, over):
    before = p.board.snapshot()
    assert p.replay(prof(dev("rpm_pf_b", "vfio-pci")), **over) != 0
    assert "profile replay: bad input" in p.lab.stdout
    assert p.board.snapshot() == before and not p.staging.exists()


@needs_ansible
def test_template_text_in_a_profile_stays_inert_and_planted_values_never_show(p):
    """The profile comes from a board the user was root on (P-0): it is copied, never templated.
    The canary (rule 8) covers the output, the report and what is left on the DPU."""
    hit = p.lab.dir / "templated"
    text = "{{ lookup('pipe', 'touch " + str(hit) + "') }}"
    profile = prof(dev("rpm_pf_b", "vfio-pci"), hw_class=text)
    profile[S_CANARY] = NONCE_CANARY
    assert p.replay(profile) != 0
    assert (p.lab.output()["status"], p.lab.output()["reason"]) == ("refused", "bad_profile")
    assert not hit.exists() and p.staged() == []
    evfile = (p.lab.dir / "extravars.json").read_text()
    calls = p.lab.log_path.read_text()
    left = json.dumps(snapshot_tree(p.snap.root), default=str)
    for value in (S_CANARY, NONCE_CANARY):
        for where in (p.lab.stdout, json.dumps(p.lab.output()), evfile, calls, left):
            assert value not in where


# ---- how the script runs ----------------------------------------------------------------------

@pytest.mark.parametrize("name", ["profile_replay.yml", "tasks/profile_capture.yml"])
def test_the_script_runs_as_root_with_python3_isolated(name):
    doc = _plays(name)
    runs = [t for t in _tasks(doc) if "ansible.builtin.script" in t]
    assert len(runs) == 1
    assert runs[0]["ansible.builtin.script"]["cmd"].split()[0] == "daolab-profile.py"
    assert runs[0]["ansible.builtin.script"]["executable"] == "/usr/bin/python3 -I"
    assert runs[0]["become"] is True


def test_no_profile_file_mentions_a_secret():
    for rel in ("profile_replay.yml", "tasks/profile_capture.yml", "files/daolab-profile.py"):
        with open(os.path.join(REPO, "playbooks", rel), encoding="utf-8") as fh:
            text = fh.read().lower()
        for word in ("secret", "token", "password", "identity"):
            assert word not in text, f"{rel}: {word}"
