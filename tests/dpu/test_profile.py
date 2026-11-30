"""B-111a: playbooks/files/daolab-profile.py, the DPU-side device profile (capture and replay).

Design v1.1 section 6, restore step 4: hugepages and driver bindings only, read back, marker last,
closed schema daolab-profile/1, roles by name, unsafe roles never touched, VF counts never
replayed.

Everything happens in a fake sysfs under tmp_path. Regular files can't behave like the kernel, so
the replay tests run the script in-process and wrap its one sysfs writer: after each write,
`Board.kernel` moves the device's `driver` link the way the PCI core does (driver_override picks
the driver at the next probe; a bound device ignores a probe). The other tests run the script as
a subprocess. Standard library + pytest only (it also runs on Python 3.10, see conftest.py).
"""
import ast
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SCRIPT = os.path.join(REPO, "playbooks", "files", "daolab-profile.py")

SDP, CPT, ML = "0002:01:00.0", "0002:20:00.0", "0000:00:10.0"
RPM_A, RPM_B, PEM = "0002:03:00.0", "0002:04:00.0", "0001:00:10.0"
ROLES = {"sdp_pf": SDP, "cpt_pf": CPT, "ml": ML, "rpm_pf_a": RPM_A, "rpm_pf_b": RPM_B, "pem": PEM}
OWNED = {"vpp": ["rpm_pf_b"], "smartnic": ["rpm_pf_a"], "ml-tvm": ["ml"]}

REPLAY_KEYS = ["status", "reason", "bound", "unsafe", "skipped", "mismatch"]
REASONS = {"ok", "bad_args", "bad_profile", "usecase_differs", "hugepages_missing",
           "marker_failed", "unsafe_device", "device_mismatch", "device_busy", "driver_missing",
           "hugepages_limit", "hugepages_mismatch", "readback_mismatch", "write_failed",
           "read_failed"}
# A fake S and a fake nonce (rule 8), built at run time.
S_CANARY = "AGE-SECRET-KEY-1" + "Q" * 58
NONCE_CANARY = "nonce-" + "c4" * 16


def _source():
    assert os.path.isfile(SCRIPT), "playbooks/files/daolab-profile.py is not written yet"
    with open(SCRIPT, encoding="utf-8") as fh:
        return fh.read()


def load_module():
    _source()
    spec = importlib.util.spec_from_file_location("daolab_profile_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Board:
    """The fake board: the six named devices, two hugepage sizes, /proc, /dev/vfio, /run."""

    def __init__(self, root):
        self.root = root
        self.sys = root / "sys"
        self.devices = self.sys / "bus" / "pci" / "devices"
        self.drivers = self.sys / "bus" / "pci" / "drivers"
        self.huge = self.sys / "kernel" / "mm" / "hugepages"
        self.proc, self.vfio = root / "proc", root / "vfio"
        self.marker = root / "run" / "daolab" / "profile-applied"
        self.profile = root / "profile.json"
        for d in (self.devices, self.proc, self.vfio, root / "run"):
            d.mkdir(parents=True)
        for name in ("vfio-pci", "rvu_nicpf", "rvu_af", "rvu_cptpf", "pcieport"):
            (self.drivers / name).mkdir(parents=True)
            (self.drivers / name / "unbind").write_text("")
        (self.sys / "bus" / "pci" / "drivers_probe").write_text("")
        self.device(SDP, "a065", "rvu_af", numvfs=9)
        self.device(CPT, "a0f2", "rvu_cptpf", numvfs=24)
        self.device(ML, "a092", "")
        self.device(RPM_A, "a063", "rvu_nicpf", numvfs=0)
        self.device(RPM_B, "a063", "rvu_nicpf", numvfs=0)
        self.device(PEM, "a06c", "pcieport")
        self.pages(2048, 0)
        self.pages(524288, 2)
        self.writes = []
        self.broken_probe = False
        self.page_ceiling = None

    def device(self, bdf, dev_id, driver, numvfs=None):
        d = self.devices / bdf
        d.mkdir()
        (d / "vendor").write_text("0x177d\n")
        (d / "device").write_text(f"0x{dev_id}\n")
        (d / "driver_override").write_text("(null)\n")
        if numvfs is not None:
            (d / "sriov_numvfs").write_text(f"{numvfs}\n")
        group = self.sys / "kernel" / "iommu_groups" / bdf.replace(":", "").replace(".", "")
        group.mkdir(parents=True)
        (d / "iommu_group").symlink_to(group)
        self.bind(bdf, driver)

    def bind(self, bdf, driver):
        link = self.devices / bdf / "driver"
        if link.is_symlink():
            link.unlink()
        if driver:
            link.symlink_to(self.drivers / driver)

    def driver(self, bdf):
        link = self.devices / bdf / "driver"
        return os.path.basename(os.readlink(link)) if link.is_symlink() else ""

    def pages(self, kb, n):
        d = self.huge / f"hugepages-{kb}kB"
        d.mkdir(parents=True, exist_ok=True)
        (d / "nr_hugepages").write_text(f"{n}\n")

    def nr(self, kb=524288):
        return int((self.huge / f"hugepages-{kb}kB" / "nr_hugepages").read_text())

    def hold(self, bdf, pid="4242"):
        fd = self.proc / pid / "fd"
        fd.mkdir(parents=True)
        group = os.path.basename(os.readlink(self.devices / bdf / "iommu_group"))
        (fd / "7").symlink_to(self.vfio / group)

    def kernel(self, path, text):
        """What the kernel does after one sysfs write."""
        rel = os.path.relpath(path, self.sys)
        self.writes.append((rel, text.strip()))
        if rel.endswith("/unbind"):
            self.bind(text.strip(), "")
        elif rel == "bus/pci/drivers_probe" and not self.broken_probe:
            bdf = text.strip()
            want = (self.devices / bdf / "driver_override").read_text().strip()
            if not self.driver(bdf) and want and (self.drivers / want).is_dir():
                self.bind(bdf, want)
        elif rel.endswith("/nr_hugepages") and self.page_ceiling is not None:
            with open(path, "w") as fh:
                fh.write(f"{min(int(text), self.page_ceiling)}\n")

    def snapshot(self):
        """Every file and link under the fake sysfs (to prove nothing was written)."""
        out = {}
        for dirpath, dirnames, filenames in os.walk(self.sys):
            for name in dirnames + filenames:
                p = os.path.join(dirpath, name)
                if os.path.islink(p):
                    out[p] = os.readlink(p)
                elif os.path.isfile(p):
                    with open(p) as fh:
                        out[p] = fh.read()
        return out

    # ---- running the script ----

    def roles_args(self, roles=None):
        return [f"--role={k}={v}" for k, v in (ROLES if roles is None else roles).items()]

    def capture_args(self, usecase="vpp", hw_class="sdp-pf1-vf8", roles=None):
        return ["--mode=capture", f"--sysfs={self.sys}", f"--usecase={usecase}",
                f"--hw-class={hw_class}", *self.roles_args(roles)]

    def replay_args(self, usecase="vpp", roles=None, owned=None):
        owned = OWNED.get(usecase, []) if owned is None else owned
        return ["--mode=replay", f"--sysfs={self.sys}", f"--procfs={self.proc}",
                f"--vfio-dir={self.vfio}", f"--marker={self.marker}",
                f"--profile={self.profile}", f"--usecase={usecase}", "--hugepage-kb=524288",
                "--hugepage-min=2", "--hugepage-max=24", *self.roles_args(roles),
                *[f"--replay-role={r}" for r in owned]]

    def capture(self, argv=None, **kw):
        _source()
        p = subprocess.run([sys.executable, "-I", SCRIPT, *(argv or self.capture_args(**kw))],
                           capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
        assert p.stderr == ""
        assert p.stdout.count("\n") == 1 and p.stdout.endswith("\n")
        return p.returncode, json.loads(p.stdout)

    def replay(self, profile=None, raw=None, argv=None, **kw):
        """Run the replay with the fake kernel behind its sysfs writes."""
        mod = load_module()
        mod.WAIT_SEC = 0.0                          # the fake kernel is synchronous
        real = mod._sysfs_write

        def write(path, text):
            real(path, text)
            self.kernel(path, text)
        mod._sysfs_write = write
        if raw is not None:
            self.profile.write_text(raw)
        elif profile is not None:
            self.profile.write_text(json.dumps(profile))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = mod.main(argv or self.replay_args(**kw))
        text = out.getvalue()
        assert err.getvalue() == ""
        assert text.count("\n") == 1 and text.endswith("\n")
        doc = json.loads(text)
        assert list(doc) == REPLAY_KEYS
        assert doc["status"] in ("applied", "skipped", "refused", "partial")
        assert doc["reason"] in REASONS
        assert rc == (0 if doc["status"] in ("applied", "skipped") else 1)
        assert str(self.root) not in text and "0002:" not in text and "177d" not in text
        assert not any("sriov_numvfs" in rel for rel, _ in self.writes)      # VF replay is off
        if doc["status"] != "applied":
            assert not os.path.lexists(self.marker)
        return doc


@pytest.fixture
def board(tmp_path):
    return Board(tmp_path)


def dev(role, driver, bdf=None, dev_id=None):
    ids = {"sdp_pf": "a065", "cpt_pf": "a0f2", "ml": "a092", "pem": "a06c"}
    return {"role": role, "bdf": bdf or ROLES[role],
            "id": dev_id or "177d:" + ids.get(role, "a063"), "driver": driver}


def prof(*devices, usecase="vpp", hugepages=None, **over):
    return {"schema": "daolab-profile/1", "hw_class": "sdp-pf1-vf8", "usecase": usecase,
            "devices": list(devices),
            "hugepages": {"2048": 0, "524288": 2} if hugepages is None else hugepages,
            "vf_counts": {}, **over}


def counts(doc):
    return (doc["bound"], doc["unsafe"], doc["skipped"], doc["mismatch"])


def canonical_sha(profile):
    data = json.dumps(profile, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(data).hexdigest()


# ---- the script itself (errata E-3) ------------------------------------------------------------

def test_script_is_python_3_10_stdlib_only_and_executable():
    src = _source()
    tree = ast.parse(src, feature_version=(3, 10))
    mods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            mods.add((node.module or "").split(".")[0])
    assert mods <= set(sys.stdlib_module_names)
    assert "subprocess" not in mods                      # it never runs a command
    assert src.splitlines()[0] == "#!/usr/bin/python3"
    assert os.access(SCRIPT, os.X_OK)


def test_reason_codes_and_builtin_unsafe_lists():
    mod = load_module()
    assert set(mod.REPLAY_REASONS) == REASONS
    assert {"sdp_pf", "pem"} <= set(mod.UNSAFE_ROLES)
    assert {"177d:a065", "177d:a06c"} <= set(mod.UNSAFE_IDS)
    assert "rvu_af" in mod.UNSAFE_DRIVERS


# ---- capture ----------------------------------------------------------------------------------

def test_capture_output_is_exact(board):
    board.bind(RPM_B, "vfio-pci")
    rc, doc = board.capture()
    assert rc == 0
    expected = {
        "schema": "daolab-profile/1", "hw_class": "sdp-pf1-vf8", "usecase": "vpp",
        "devices": [
            {"role": "cpt_pf", "bdf": CPT, "id": "177d:a0f2", "driver": "rvu_cptpf"},
            {"role": "ml", "bdf": ML, "id": "177d:a092", "driver": ""},
            {"role": "rpm_pf_a", "bdf": RPM_A, "id": "177d:a063", "driver": "rvu_nicpf"},
            {"role": "rpm_pf_b", "bdf": RPM_B, "id": "177d:a063", "driver": "vfio-pci"}],
        "hugepages": {"2048": 0, "524288": 2},
        "vf_counts": {"cpt_pf": 24, "rpm_pf_a": 0, "rpm_pf_b": 0}}
    assert json.dumps(doc) == json.dumps(expected)        # the order too


def test_capture_writes_nothing(board):
    before = board.snapshot()
    assert board.capture()[0] == 0
    assert board.snapshot() == before
    assert not board.marker.exists()


def test_capture_accepts_a_use_case_without_a_hw_class(board):
    rc, doc = board.capture(usecase="ml-tvm", hw_class="")
    assert rc == 0 and (doc["hw_class"], doc["usecase"]) == ("", "ml-tvm")


def test_capture_leaves_out_a_role_whose_live_device_is_unsafe(board):
    roles = {"ml": PEM, "rpm_pf_a": RPM_A, "rpm_pf_b": RPM_B}   # one digit off: the PEM
    board.bind(RPM_A, "rvu_af")
    rc, doc = board.capture(roles=roles)
    assert rc == 0 and [d["role"] for d in doc["devices"]] == ["rpm_pf_b"]
    assert set(doc["vf_counts"]) == {"rpm_pf_b"}


def test_capture_honours_extra_unsafe_lists(board):
    argv = board.capture_args() + ["--unsafe-role=ml", "--unsafe-id=177d:a0f2",
                                   "--unsafe-driver=rvu_nicpf"]
    rc, doc = board.capture(argv=argv)
    assert rc == 0 and doc["devices"] == []


def test_capture_leaves_out_an_absent_device(board):
    rc, doc = board.capture(roles={"ml": "0000:00:11.0", "rpm_pf_a": RPM_A})
    assert rc == 0 and [d["role"] for d in doc["devices"]] == ["rpm_pf_a"]


def test_capture_refuses_what_it_cannot_read(board):
    (board.devices / ML / "vendor").unlink()
    assert board.capture() == (1, {"status": "refused", "reason": "read_failed"})


@pytest.mark.parametrize("extra", [["--mode=capture"], ["--bogus=1"], ["--role=ml=0000:00:10.0"],
                                   ["--role=x=../../etc"], ["--role=ML=0000:00:11.0"],
                                   ["--role=other=" + ML]])
def test_capture_bad_args(board, extra):
    assert board.capture(argv=board.capture_args() + extra) == (
        1, {"status": "refused", "reason": "bad_args"})


# ---- replay: what it applies ------------------------------------------------------------------

def test_replay_binds_reads_back_and_writes_the_marker_last(board):
    p = prof(dev("cpt_pf", "rvu_cptpf"), dev("rpm_pf_b", "vfio-pci"),
             hugepages={"2048": 0, "524288": 4})
    doc = board.replay(p)
    assert (doc["status"], doc["reason"]) == ("applied", "ok")
    assert counts(doc) == (1, 0, 1, 0)
    assert board.driver(RPM_B) == "vfio-pci" and board.nr() == 4
    assert board.writes == [
        ("kernel/mm/hugepages/hugepages-524288kB/nr_hugepages", "4"),
        ("bus/pci/drivers/rvu_nicpf/unbind", RPM_B),
        (f"bus/pci/devices/{RPM_B}/driver_override", "vfio-pci"),
        ("bus/pci/drivers_probe", RPM_B)]
    assert board.marker.read_text() == canonical_sha(p) + "\n"


def test_the_marker_is_not_there_until_every_readback_passed(board):
    seen = []
    real = board.kernel

    def kernel(path, text):
        seen.append(board.marker.exists())
        real(path, text)
    board.kernel = kernel
    assert board.replay(prof(dev("rpm_pf_b", "vfio-pci")))["status"] == "applied"
    assert seen and not any(seen)
    assert os.listdir(board.marker.parent) == ["profile-applied"]      # no temp file left


def test_replay_changes_nothing_when_the_board_already_matches(board):
    doc = board.replay(prof(dev("rpm_pf_b", "rvu_nicpf")))
    assert doc["status"] == "applied" and counts(doc) == (0, 0, 0, 0)
    assert board.writes == [] and board.marker.exists()


def test_replay_can_leave_the_ml_device_unbound(board):
    board.bind(ML, "vfio-pci")
    doc = board.replay(prof(dev("ml", ""), usecase="ml-tvm"), usecase="ml-tvm")
    assert doc["status"] == "applied" and board.driver(ML) == ""
    assert (board.devices / ML / "driver_override").read_text().strip() == ""
    assert not any(rel == "bus/pci/drivers_probe" for rel, _ in board.writes)


def test_replay_binds_an_unbound_device(board):
    doc = board.replay(prof(dev("ml", "vfio-pci"), usecase="ml-tvm"), usecase="ml-tvm")
    assert doc["status"] == "applied" and board.driver(ML) == "vfio-pci"
    assert not any(rel.endswith("/unbind") for rel, _ in board.writes)


def test_the_marker_hash_does_not_depend_on_whitespace_or_key_order(board):
    p = prof(dev("rpm_pf_b", "rvu_nicpf"))
    shuffled = json.dumps(dict(reversed(list(p.items()))), indent=3)
    assert board.replay(raw=shuffled)["status"] == "applied"
    assert board.marker.read_text().strip() == canonical_sha(p)


# ---- replay: Q2, only roles the use case owns --------------------------------------------------

@pytest.mark.parametrize("usecase", ["tls-proxy-nginx", "smartnic", "diy"])
def test_a_role_the_use_case_does_not_own_is_skipped(board, usecase):
    p = prof(dev("rpm_pf_b", "vfio-pci"), dev("cpt_pf", "vfio-pci"), usecase=usecase)
    doc = board.replay(p, usecase=usecase)
    assert doc["status"] == "applied" and counts(doc) == (0, 0, 2, 0)
    assert board.writes == []


def test_cpt_pf_is_never_rebound_even_if_listed_as_owned(board):
    doc = board.replay(prof(dev("cpt_pf", "vfio-pci")), owned=["cpt_pf"])
    assert doc["status"] == "partial" and board.writes == []
    assert board.driver(CPT) == "rvu_cptpf"


def test_a_usecase_mismatch_is_skipped(board):
    board.marker.parent.mkdir()
    doc = board.replay(prof(dev("rpm_pf_a", "vfio-pci"), usecase="smartnic"), usecase="vpp")
    assert (doc["status"], doc["reason"]) == ("skipped", "usecase_differs")
    assert board.writes == []


# ---- replay: unsafe devices -------------------------------------------------------------------

@pytest.mark.parametrize("device", [
    dev("sdp_pf", "vfio-pci"),
    dev("pem", "vfio-pci"),
    dev("rpm_pf_b", "vfio-pci", bdf=SDP),                       # a safe name on the SDP PF
    dev("rpm_pf_b", "vfio-pci", bdf=PEM),
    dev("rpm_pf_b", "vfio-pci", bdf=SDP, dev_id="177d:a065"),
], ids=["sdp_pf", "pem", "bdf-of-sdp", "bdf-of-pem", "sdp-id"])
def test_an_unsafe_device_is_never_touched(board, device):
    owned = ["rpm_pf_b", "sdp_pf", "pem"]                       # even if the config lists them
    doc = board.replay(prof(device), owned=owned)
    assert (doc["status"], doc["reason"]) == ("partial", "unsafe_device")
    assert counts(doc) == (0, 1, 0, 0)
    assert board.writes == []
    assert board.driver(SDP) == "rvu_af" and board.driver(PEM) == "pcieport"


def test_the_live_board_decides_not_the_config(board):
    """The inventory itself is wrong (a typo): the live id and driver still protect the device."""
    for bdf in (SDP, PEM):
        roles = {"rpm_pf_b": bdf}
        device = dev("rpm_pf_b", "vfio-pci", bdf=bdf)
        doc = board.replay(prof(device), roles=roles)
        assert doc["reason"] == "unsafe_device" and board.writes == []


def test_a_safe_id_on_an_unsafe_live_driver_is_not_touched(board):
    board.bind(RPM_B, "rvu_af")
    doc = board.replay(prof(dev("rpm_pf_b", "vfio-pci")))
    assert doc["reason"] == "unsafe_device" and board.writes == []
    assert board.driver(RPM_B) == "rvu_af"


def test_the_other_devices_continue_after_an_unsafe_one(board):
    doc = board.replay(prof(dev("sdp_pf", "vfio-pci"), dev("rpm_pf_b", "vfio-pci")))
    assert (doc["status"], doc["reason"]) == ("partial", "unsafe_device")
    assert counts(doc) == (1, 1, 0, 0)
    assert board.driver(RPM_B) == "vfio-pci" and board.driver(SDP) == "rvu_af"
    assert not any(SDP in rel or SDP == text for rel, text in board.writes)


# ---- replay: what stops one device ------------------------------------------------------------

@pytest.mark.parametrize("device", [
    dev("rpm_pf_b", "vfio-pci", bdf=RPM_A),                     # not this role's address
    dev("rpm_pf_b", "vfio-pci", dev_id="177d:a0f2"),            # not the live id
    dev("rpm_pf_b", ""),                                        # not a driver of this role
    dev("rpm_pf_b", "pcieport"),
    dev("rpm_pf_b", "rvu_af"),
], ids=["bdf", "id", "unbound", "other-driver", "unsafe-driver"])
def test_a_device_that_does_not_fit_its_role_is_not_touched(board, device):
    doc = board.replay(prof(device))
    assert (doc["status"], doc["reason"]) == ("partial", "device_mismatch")
    assert counts(doc) == (0, 0, 0, 1) and board.writes == []


def test_the_ml_device_never_gets_a_network_driver(board):
    doc = board.replay(prof(dev("ml", "rvu_nicpf"), usecase="ml-tvm"), usecase="ml-tvm")
    assert doc["reason"] == "device_mismatch" and board.writes == []


def test_a_missing_target_driver_leaves_the_device_bound(board):
    (board.drivers / "vfio-pci" / "unbind").unlink()
    (board.drivers / "vfio-pci").rmdir()
    doc = board.replay(prof(dev("rpm_pf_b", "vfio-pci")))
    assert (doc["status"], doc["reason"]) == ("partial", "driver_missing")
    assert board.writes == [] and board.driver(RPM_B) == "rvu_nicpf"


def test_a_device_held_through_vfio_is_not_unbound(board):
    board.bind(RPM_B, "vfio-pci")
    board.hold(RPM_B)
    doc = board.replay(prof(dev("rpm_pf_b", "rvu_nicpf")))
    assert (doc["status"], doc["reason"]) == ("partial", "device_busy")
    assert board.writes == [] and board.driver(RPM_B) == "vfio-pci"


def test_a_vfio_device_without_an_iommu_group_counts_as_held(board):
    board.bind(RPM_B, "vfio-pci")
    (board.devices / RPM_B / "iommu_group").unlink()
    assert board.replay(prof(dev("rpm_pf_b", "rvu_nicpf")))["reason"] == "device_busy"
    assert board.writes == []


def test_a_failed_bind_readback_is_partial(board):
    board.broken_probe = True
    doc = board.replay(prof(dev("rpm_pf_b", "vfio-pci")))
    assert (doc["status"], doc["reason"]) == ("partial", "readback_mismatch")
    assert counts(doc) == (0, 0, 0, 1)


def test_a_failed_write_is_partial(board):
    (board.sys / "bus" / "pci" / "drivers_probe").unlink()
    doc = board.replay(prof(dev("rpm_pf_b", "vfio-pci")))
    assert (doc["status"], doc["reason"]) == ("partial", "write_failed")
    assert not (board.sys / "bus" / "pci" / "drivers_probe").exists()     # never created


def test_an_unreadable_proc_is_a_read_failure_and_nothing_is_unbound(board):
    board.proc.rmdir()
    doc = board.replay(prof(dev("rpm_pf_b", "vfio-pci")))
    assert (doc["status"], doc["reason"]) == ("partial", "read_failed")
    assert counts(doc) == (0, 0, 0, 1)
    assert board.writes == [] and board.driver(RPM_B) == "rvu_nicpf"


def test_the_first_problem_is_the_reason_when_a_later_write_fails(board):
    (board.sys / "bus" / "pci" / "drivers_probe").unlink()
    doc = board.replay(prof(dev("sdp_pf", "vfio-pci"), dev("rpm_pf_b", "vfio-pci")))
    assert (doc["status"], doc["reason"]) == ("partial", "unsafe_device")
    assert counts(doc) == (0, 1, 0, 1)


# ---- replay: hugepages --------------------------------------------------------------------------

def test_a_hugepage_readback_mismatch_is_partial_and_binds_nothing(board):
    board.page_ceiling = 3
    doc = board.replay(prof(dev("rpm_pf_b", "vfio-pci"), hugepages={"524288": 6}))
    assert (doc["status"], doc["reason"]) == ("partial", "hugepages_mismatch")
    assert board.nr() == 3 and board.driver(RPM_B) == "rvu_nicpf"


@pytest.mark.parametrize("recorded", [{}, {"2048": 0, "524288": 0}])
def test_a_driver_that_needs_hugepages_with_none_recorded_fails_closed(board, recorded):
    doc = board.replay(prof(dev("rpm_pf_b", "vfio-pci"), hugepages=recorded))
    assert (doc["status"], doc["reason"]) == ("refused", "hugepages_missing")
    assert board.writes == [] and board.nr() == 2


@pytest.mark.parametrize("n", [1, 25, 100000])
def test_a_count_outside_the_limits_is_never_written_nor_clamped(board, n):
    doc = board.replay(prof(dev("rpm_pf_b", "rvu_nicpf"), hugepages={"524288": n}))
    assert (doc["status"], doc["reason"]) == ("partial", "hugepages_limit")
    assert board.writes == [] and board.nr() == 2


def test_another_page_size_is_compared_but_never_written(board):
    doc = board.replay(prof(hugepages={"2048": 512, "524288": 2}))
    assert (doc["status"], doc["reason"]) == ("partial", "hugepages_mismatch")
    assert board.writes == [] and board.nr(2048) == 0


def test_a_size_that_was_not_recorded_is_left_alone(board):
    doc = board.replay(prof(dev("rpm_pf_b", "rvu_nicpf"), hugepages={"2048": 0}))
    assert doc["status"] == "applied" and board.writes == []


# ---- replay: the closed schema ------------------------------------------------------------------

def _with(**over):
    return prof(dev("rpm_pf_b", "vfio-pci"), **over)


def _without(key):
    p = _with()
    del p[key]
    return p


BAD_PROFILES = {
    "extra-top": _with(extra=1),
    "extra-in-device": prof({**dev("rpm_pf_b", "vfio-pci"), "note": "x"}),
    "missing-top": _without("vf_counts"),
    "schema": _with(schema="daolab-profile/2"),
    "usecase-shape": _with(usecase="{{ lookup('env','HOME') }}"),
    "hw-class-type": _with(hw_class=None),
    "devices-type": _with(devices={}),
    "role-shape": prof(dev("rpm_pf_b", "vfio-pci") | {"role": "../x"}),
    "bdf-shape": prof(dev("rpm_pf_b", "vfio-pci", bdf="../../0002:04:00.0")),
    "bdf-newline": prof(dev("rpm_pf_b", "vfio-pci", bdf=RPM_B + "\n")),
    "driver-shape": prof(dev("rpm_pf_b", "../vfio-pci")),
    "driver-dots": prof(dev("rpm_pf_b", "..")),
    "duplicate-role": prof(dev("rpm_pf_b", "vfio-pci"), dev("rpm_pf_b", "rvu_nicpf")),
    "duplicate-bdf": prof(dev("rpm_pf_b", "vfio-pci"), dev("rpm_pf_a", "vfio-pci", bdf=RPM_B)),
    "count-bool": _with(hugepages={"524288": True}),
    "count-negative": _with(hugepages={"524288": -1}),
    "count-float": _with(hugepages={"524288": 2.0}),
    "size-shape": _with(hugepages={"512MB": 2}),
    "vf-role-unknown": _with(vf_counts={"cpt_pf": 24}),
    "vf-count-type": _with(vf_counts={"rpm_pf_b": "1"}),
    "not-an-object": [],
}


@pytest.mark.parametrize("name", sorted(BAD_PROFILES))
def test_a_profile_outside_the_closed_schema_is_refused(board, name):
    doc = board.replay(raw=json.dumps(BAD_PROFILES[name]))
    assert (doc["status"], doc["reason"]) == ("refused", "bad_profile")
    assert counts(doc) == (0, 0, 0, 0) and board.writes == []


@pytest.mark.parametrize("raw", [
    "", "{", "null", "\x00", "[" * 5000,
    '{"schema": "daolab-profile/1", ' + json.dumps(prof())[1:],          # a duplicate key
    json.dumps(prof()) + " " * (1 << 17),                                 # over the size cap
], ids=["empty", "cut", "null", "nul", "deep", "duplicate-key", "too-big"])
def test_a_profile_that_is_not_plain_json_is_refused(board, raw):
    doc = board.replay(raw=raw)
    assert (doc["status"], doc["reason"]) == ("refused", "bad_profile") and board.writes == []


def test_a_symlinked_or_missing_profile_is_refused(board):
    assert board.replay()["reason"] == "bad_profile"
    real = board.root / "real.json"
    real.write_text(json.dumps(prof()))
    board.profile.symlink_to(real)
    assert board.replay()["reason"] == "bad_profile"


# ---- replay: the marker and the arguments -----------------------------------------------------

def test_an_old_marker_goes_before_the_first_change(board):
    board.marker.parent.mkdir()
    board.marker.write_text("old\n")
    seen = []
    real = board.kernel

    def kernel(path, text):
        seen.append(board.marker.exists())
        real(path, text)
    board.kernel = kernel
    board.broken_probe = True
    assert board.replay(prof(dev("rpm_pf_b", "vfio-pci")))["status"] == "partial"
    assert seen and not any(seen)


def test_a_marker_dir_that_is_a_symlink_is_refused_before_any_change(board):
    outside = board.root / "outside"
    outside.mkdir()
    board.marker.parent.symlink_to(outside)
    doc = board.replay(prof(dev("rpm_pf_b", "vfio-pci")))
    assert (doc["status"], doc["reason"]) == ("refused", "marker_failed")
    assert board.writes == [] and os.listdir(outside) == []


@pytest.mark.parametrize("extra", [["--usecase=vpp"], ["--bogus=1"], ["--hugepage-kb=2048"],
                                   ["--replay-role=../x"], ["--role=other=" + RPM_B],
                                   ["--hw-class=sdp-pf1-vf8"]])
def test_replay_bad_args(board, extra):
    board.profile.write_text(json.dumps(prof()))
    doc = board.replay(argv=board.replay_args() + extra)
    assert (doc["status"], doc["reason"]) == ("refused", "bad_args") and board.writes == []


# ---- canary (rule 8) --------------------------------------------------------------------------

@pytest.mark.parametrize("canary", [S_CANARY, NONCE_CANARY])
def test_a_planted_value_is_never_echoed(board, canary):
    """Text planted in the profile or in sysfs is refused by a fixed code, never repeated."""
    for p in (_with(usecase=canary), _with(**{canary: 1}), prof(dev("rpm_pf_b", canary + "!"))):
        assert canary not in json.dumps(board.replay(raw=json.dumps(p)))
    (board.devices / ML / "device").write_text(canary + "\n")
    rc, doc = board.capture()
    assert rc == 1 and doc == {"status": "refused", "reason": "read_failed"}
