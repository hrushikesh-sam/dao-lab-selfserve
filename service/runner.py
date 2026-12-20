"""Runner — executes the procedures an engine job stands for (B-22).

plan/09 §6 and §9: a job is one of `deploy`, `cleanup`, `health_probe`; the runner has one
function per procedure plus `verify_clean`, which proves a cleanup left nothing behind.
`DAOLAB_RUNNER` picks the backend:

  * ``mock``    — a fake that sleeps through each step and records it, so the whole flow
                  (booking, deploy, cleanup, quarantine) can be demonstrated with no testbed.
  * ``ansible`` — the real thing (B-84): the playbooks, through ansible-runner.

The runner never touches the database. Every function takes the reservation (anything that
supports ``res["id"]``, e.g. a sqlite Row or dict) and a *step sink*: a callable
``step(name, state="ok", detail=None)`` that is called as each step finishes, so progress is
visible while the job is still running. `job_sink` builds a sink that writes the steps onto a
job row. Each function returns a `RunResult`.
"""
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Mapping, Protocol

from . import config, models

log = logging.getLogger("daolab.runner")

RUNNER_NAMES = ("ansible", "mock")
# `health` (B-68) drops the mock's per-reservation exporter so the health badge can be
# observed going healthy -> unknown/down. `capture` (B-109c) makes the mock's snapshot capture
# report `refused`, so the keep-the-home-and-quarantine path can be exercised.
MOCK_FAIL_TARGETS = ("deploy", "cleanup", "health", "capture")

# Where the mock exporter drops Prometheus file_sd target files (B-68); Prometheus in
# deploy/otel/ reads the same directory (mounted at /etc/prometheus/targets).
OTEL_TARGETS_DIR = os.environ.get("DAOLAB_OTEL_TARGETS_DIR", "deploy/otel/targets")

# The steps the mock walks through (names follow plan/09 §6 and §9). `terminate-user` is the
# DPU session kill (`loginctl terminate-user lab` / `pkill -u lab`, plan/09 §7): it runs first
# so access is revoked at `end_at` even if the rest of teardown fails.
DEPLOY_STEPS = ("lease_ips", "dpu_prepare", "create_vms", "post_vm_ips", "start_app", "verify")
CLEANUP_STEPS = ("terminate-user", "destroy_vms", "unbind_vfs", "stop_app")
VERIFY_CLEAN_STEPS = ("check_vms", "check_vfs", "check_sessions", "check_ips")
RECONCILE_STEPS = ("destroy_vms", "rebind_vfs", "stop_app", "kill_sessions")   # B-72
PROBE_STEPS = ("ping_vms", "check_dpu_app")
FAIL_AT_DEPLOY_STEP = "create_vms"       # where DAOLAB_MOCK_FAIL=deploy breaks the deploy
# B-109c: the end-of-slot save (snapshot_capture.yml, home_wipe.yml, verify_clean.yml's home check)
CAPTURE_STEPS = ("capture", "fetch_snapshot")
WIPE_STEPS = ("wipe_home",)
HOME_CHECK_STEP = "check_home"
SNAPSHOT_PUBLIC_ID_RE = re.compile(r"^[0-9a-f]{32}$")
SNAPSHOT_RECIPIENT_RE = re.compile(r"^age1[qpzry9x8gf2tvdw0s3jn54khce6mua7l]{58}$")
# B-110: the restore (snapshot_stage.yml stages the ciphertext; the engine then runs
# daolab-restore.py over dputransport with S on stdin, never through Ansible)
STAGE_STEPS = ("stage_snapshot",)
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
# B-111b: the device profile's replay after a restore (profile_replay.yml): the one-line report
# of daolab-profile.py, with its closed list of reasons
REPLAY_STEPS = ("replay_profile",)
REPLAY_KEYS = ("status", "reason", "bound", "unsafe", "skipped", "mismatch")
REPLAY_REASONS = ("ok", "bad_args", "bad_profile", "usecase_differs", "hugepages_missing",
                  "marker_failed", "unsafe_device", "device_mismatch", "device_busy",
                  "driver_missing", "hugepages_limit", "hugepages_mismatch",
                  "readback_mismatch", "write_failed", "read_failed")
DPU_RESTORE_DIR = "/var/lib/daolab/restore"
RESTORE_SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                              "playbooks", "files", "daolab-restore.py")
# B-112b-2: the tripwire (tripwire_stage.yml stages the checker; the baseline goes over
# dputransport's stdin, never through Ansible)
DPU_TRIPWIRE_SCRIPT = "/var/lib/daolab/tripwire/daolab-tripwire.py"
TRIPWIRE_MODES = ("check", "collect")
TRIPWIRE_TIMEOUT_SEC = 300


class RunnerError(Exception):
    """A configuration problem (unknown runner, bad DAOLAB_MOCK_FAIL) or an unsupported job."""


@dataclass(frozen=True)
class RunResult:
    """Outcome of one runner call. For `verify_clean`, ok means *clean*: `residue` is then
    empty; otherwise it lists what is left, one ``kind:ident`` string per item (B-70)."""
    ok: bool
    error: str | None = None
    residue: tuple[str, ...] = ()


# B-70: residue is a structured list. Each item is ``<kind>:<ident>`` so it reads well in a
# job error / audit row and can still be acted on (plan/09 §9 lists what verify checks):
#   vm:daolab-r12-backend   a VM of the reservation still exists on XCP-ng
#   vf:0000:5e:01.0         an E810/SDP VF is not back to pci-assignable
#   dpu_session:lab         processes of the shared DPU login are still running
#   dpu_app:<unit>          a use-case app unit is still active on the DPU
#   ip:10.30.0.101          a leased address still answers ping
#   dpu_hugepages:6         512 MB hugepages still reserved above the board's baseline
# Phase 8 (§5.7; DDL v4.1 §4.4), only on snapshot-enabled setups:
#   home:lab                /home/lab is not proven equal to /etc/skel (kept: no saved snapshot)
#   restore_incomplete:<public_id>   B-110: a restore that did not finish
# ... and on every setup whose DPU's hw_class has a tripwire baseline (B-112b-2):
#   tripwire:<class>:<n>    n differences from the baseline in a tripwire class, outside the home
RESIDUE_KINDS = ("vm", "vf", "dpu_session", "dpu_app", "dpu_hugepages", "ip",
                 "home", "tripwire", "restore_incomplete")
CHECK_FOR_KIND = {"vm": "check_vms", "vf": "check_vfs", "dpu_session": "check_sessions",
                  "dpu_app": "check_sessions", "dpu_hugepages": "check_sessions",
                  "ip": "check_ips", "home": HOME_CHECK_STEP, "tripwire": "check_tripwire",
                  "restore_incomplete": HOME_CHECK_STEP}


def residue_item(kind: str, ident: str) -> str:
    if kind not in RESIDUE_KINDS:
        raise ValueError(f"unknown residue kind {kind!r}; expected one of {RESIDUE_KINDS}")
    return f"{kind}:{ident}"


def parse_residue(item: str) -> tuple[str, str]:
    """``"vm:daolab-r1-a"`` -> ``("vm", "daolab-r1-a")``; anything unstructured -> ("other", item)."""
    kind, sep, ident = item.partition(":")
    return (kind, ident) if sep and kind in RESIDUE_KINDS else ("other", item)


def _field(res: Mapping, key: str, default=None):
    """`res[key]` for a dict or a sqlite Row, `default` when the key is absent."""
    try:
        return res[key]
    except (KeyError, IndexError):
        return default


StepSink = Callable[..., None]           # step(name, state="ok", detail=None)


def _prom_label(value) -> str:
    """Escape a Prometheus label value for the text exposition format: backslash, double
    quote and newline are the three characters that must be escaped."""
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


class Runner(Protocol):
    def deploy(self, res: Mapping, step: StepSink) -> RunResult: ...
    def cleanup(self, res: Mapping, step: StepSink) -> RunResult: ...
    def probe(self, res: Mapping, step: StepSink) -> RunResult: ...
    def verify_clean(self, res: Mapping, step: StepSink) -> RunResult: ...
    def reconcile(self, res: Mapping, step: StepSink) -> RunResult: ...
    # B-73, the orphan sweep (optional: the engine skips the sweep for a runner without them).
    # P-0d: listing gives (XO id, name) pairs; destroying takes XO ids only, never a name.
    def tagged_vms(self) -> list[models.TaggedVm]: ...
    def destroy_vms(self, ids: list[str], step: StepSink) -> RunResult: ...
    # B-109c, the end-of-slot save (optional: without them a snapshot-enabled setup fails closed,
    # keeps its home and is quarantined). capture returns (result, the capture script's report).
    def capture(self, res: Mapping, step: StepSink, *, recipient: str, public_id: str,
                cap_bytes: int, fetch_to: str) -> tuple[RunResult, dict | None]: ...
    def wipe(self, res: Mapping, step: StepSink, *, allowed: bool) -> RunResult: ...
    # B-110, the restore (optional: without `stage` a restore job fails before its ticket is
    # taken). stage returns (result, {"staged": True, "owner_uid": n}); transport_for gives the
    # DPU transport (dputransport) the engine streams S through.
    def stage(self, res: Mapping, step: StepSink, *, public_id: str, src: str,
              age_sha256: str) -> tuple[RunResult, dict | None]: ...
    def unstage(self, res: Mapping, step: StepSink, *, public_id: str) -> RunResult: ...
    def transport_for(self, res: Mapping): ...
    # B-111b, the replay of hdr.json's device profile after a restore (optional: without it a
    # restore whose replay the engine doesn't skip is restore_incomplete). Returns (result, the
    # replay's report or None); the engine checks the report with replay_report_ok.
    def replay(self, res: Mapping, step: StepSink, *,
               profile: dict) -> tuple[RunResult, dict | None]: ...
    # B-112b-2, the tripwire (optional: without it a setup that has a baseline is never clean).
    # Stages the checker and runs it with `data` (the baseline, or the collect document) as its
    # stdin; returns (rc, stdout) for service.tripwire to parse. Raises a fixed-code
    # TripwireError or TransportError when it can't run.
    def tripwire(self, res: Mapping, step: StepSink, *, mode: str,
                 data: bytes) -> tuple[int, bytes]: ...


def _run_checker(transport, mode: str, data: bytes) -> tuple[int, bytes]:
    return transport.run_root_text(DPU_TRIPWIRE_SCRIPT, ["--mode", mode], stdin=data,
                                   timeout=TRIPWIRE_TIMEOUT_SEC)


def _check_mode(mode: str) -> None:
    if mode not in TRIPWIRE_MODES:
        raise ValueError(f"unknown tripwire mode; expected one of {TRIPWIRE_MODES}")


def stage_args_ok(public_id, src, age_sha256) -> bool:
    """The restore staging's inputs have the shapes snapshot_stage.yml asserts (B-110)."""
    return (isinstance(public_id, str) and SNAPSHOT_PUBLIC_ID_RE.fullmatch(public_id) is not None
            and isinstance(src, str) and os.path.isabs(src) and os.path.normpath(src) == src
            and src.endswith(f"/{public_id}.age")
            and isinstance(age_sha256, str) and SHA256_RE.fullmatch(age_sha256) is not None)


def replay_report_ok(doc) -> bool:
    """The replay's report exactly as daolab-profile.py's contract says (B-111b)."""
    if not isinstance(doc, dict) or list(doc) != list(REPLAY_KEYS):
        return False
    status, reason = doc["status"], doc["reason"]
    if not isinstance(status, str) or not isinstance(reason, str) or reason not in REPLAY_REASONS:
        return False
    if not all(type(doc[k]) is int and doc[k] >= 0 for k in REPLAY_KEYS[2:]):
        return False
    if status == "applied":
        return reason == "ok" and doc["unsafe"] == 0 and doc["mismatch"] == 0
    if status == "skipped":
        return reason == "usecase_differs"
    return status in ("refused", "partial") and reason not in ("ok", "usecase_differs")


def dpu_member(res: Mapping) -> str:
    """The inventory name of the setup's one `kind: dpu` member (as tasks/resolve.yml)."""
    from . import dputransport
    dpus = [m.get("name") for m in (_field(res, "members", []) or []) if m.get("kind") == "dpu"]
    if len(dpus) != 1 or not isinstance(dpus[0], str):
        raise dputransport.TransportError("dputransport:inventory")
    return dpus[0]


def snapshot_args_ok(recipient, public_id, cap_bytes, fetch_to) -> bool:
    """The capture's inputs have the shapes snapshot_capture.yml asserts (B-109c)."""
    return (isinstance(recipient, str) and SNAPSHOT_RECIPIENT_RE.fullmatch(recipient) is not None
            and isinstance(public_id, str) and SNAPSHOT_PUBLIC_ID_RE.fullmatch(public_id) is not None
            and isinstance(cap_bytes, int) and not isinstance(cap_bytes, bool) and cap_bytes > 0
            and isinstance(fetch_to, str) and os.path.isabs(fetch_to)
            and fetch_to.endswith(f"/{public_id}.age.part"))


_MOCK_VM_NS = uuid.UUID("5f0d7c1e-3a2b-4c6d-9e8f-0a1b2c3d4e5f")


def mock_vm_id(name: str) -> str:
    """The XO-style id MockRunner gives the VM `name` (stable, so tests can compute it)."""
    return str(uuid.uuid5(_MOCK_VM_NS, name))


def parse_mock_fail(text: str) -> frozenset[str]:
    """``DAOLAB_MOCK_FAIL`` is empty or a comma-separated subset of ``MOCK_FAIL_TARGETS``
    (``deploy`` / ``cleanup`` / ``health`` / ``capture``)."""
    names = [n.strip() for n in (text or "").split(",") if n.strip()]
    unknown = [n for n in names if n not in MOCK_FAIL_TARGETS]
    if unknown:
        raise RunnerError(f"unknown DAOLAB_MOCK_FAIL value(s) {unknown}; "
                          f"expected a comma-separated subset of {MOCK_FAIL_TARGETS}")
    return frozenset(names)


class MockExporter:
    """A fake telemetry exporter for one reservation (B-68).

    Stands in for the per-VM/DPU OTel agents so the health badge can be exercised with no
    testbed. It serves the Prometheus exposition format on ``/metrics`` and registers itself
    as a scrape target through Prometheus **file-based service discovery**: it writes
    ``<targets_dir>/res-<id>.json`` carrying the ``daolab_reservation`` label, so
    ``up{daolab_reservation="<id>"}`` (the `vms_up` rule, plan/09 §8) is generated while the
    exporter runs. `stop` removes the target file, so the series goes stale and health falls
    back to `unknown` after `DAOLAB_HEALTH_STALE_SEC` — the demoed healthy -> unknown/down.

    Binds an ephemeral port by default; `target` is the ``host:port`` Prometheus scrapes.
    """

    def __init__(self, reservation_id: int, *, labels: Mapping | None = None,
                 targets_dir: str | None = None, host: str = "127.0.0.1", port: int = 0):
        self.reservation_id = reservation_id
        self.host = host
        self.port = port
        self.targets_dir = targets_dir or OTEL_TARGETS_DIR
        self.labels = {"daolab_reservation": str(reservation_id)}
        if labels:
            self.labels.update({str(k): str(v) for k, v in labels.items()})
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._target_file: str | None = None
        self._started = time.time()

    @property
    def target(self) -> str:
        return f"{self.host}:{self.port}"

    # The series the use-case health rules read (usecases/*.yml `health:`), so a mock deploy
    # reads `healthy` end to end; Prometheus adds `up` itself. App series carry the DPU's
    # host label like the rules do. Counters grow at a steady rate so rate() is > 0.
    # Names as the 0.160 collector's remote-write stores them (B-86): unit `1` gauges get
    # `_ratio`, counters get `_total`.
    GAUGES = (("tcpcheck_status_ratio", {"port": "22"}), ("httpcheck_status", {"http_status_class": "2xx"}),
              ("vpp_up", {"host": "dpu-01"}), ("nginx_up", {"host": "dpu-01"}),
              ("smartnic_up", {"host": "dpu-01"}), ("ml_up", {"host": "dpu-01"}),
              ("ml_last_smoke_ok", {"host": "dpu-01"}))
    COUNTERS = (("vpp_interface_rx_packets_total", {"host": "dpu-01"}, 1000.0),
                ("smartnic_offload_pps", {"host": "dpu-01"}, 500.0))

    def _metrics_text(self) -> str:
        def series(name, extra, value):
            labels = {**self.labels, **extra}
            label_str = ",".join(f'{k}="{_prom_label(v)}"' for k, v in sorted(labels.items()))
            return f"{name}{{{label_str}}} {value}\n"

        elapsed = max(0.0, time.time() - self._started)
        out = ["# HELP daolab_mock_up Mock agent liveness (B-68).\n",
               "# TYPE daolab_mock_up gauge\n", series("daolab_mock_up", {}, 1)]
        for name, extra in self.GAUGES:
            out += [f"# TYPE {name} gauge\n", series(name, extra, 1)]
        for name, extra, per_sec in self.COUNTERS:
            out += [f"# TYPE {name} counter\n", series(name, extra, round(per_sec * elapsed, 3))]
        return "".join(out)

    def _write_target_file(self) -> None:
        os.makedirs(self.targets_dir, exist_ok=True)
        path = os.path.join(self.targets_dir, f"res-{self.reservation_id}.json")
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"targets": [self.target], "labels": self.labels}, fh)
        os.replace(tmp, path)
        self._target_file = path

    def start(self) -> "MockExporter":
        exporter = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path != "/metrics":
                    self.send_error(404)
                    return
                body = exporter._metrics_text().encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):        # keep the lab logs quiet
                pass

        self._httpd = ThreadingHTTPServer((self.host, self.port), Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever,
                                        name=f"mock-exporter-{self.reservation_id}", daemon=True)
        self._thread.start()
        self._write_target_file()
        return self

    def stop(self) -> None:
        if self._target_file and os.path.exists(self._target_file):
            os.remove(self._target_file)
        self._target_file = None
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None


class InternalApi:
    """The playbook-side calls of the daolab API (plan/09 §6), for the mock runner (B-44):
    `POST /internal/leases`, `/internal/leases/conflict` and `/internal/vm-ip`, authenticated
    with X-Daolab-Secret. Raises RunnerError carrying the API's error message."""

    def __init__(self, api_url: str, secret: str, timeout: float = 10.0):
        self.base = api_url.rstrip("/")
        self.secret = secret
        self.timeout = timeout

    def post(self, path: str, body: dict) -> dict:
        req = urllib.request.Request(
            self.base + path, data=json.dumps(body).encode(), method="POST",
            headers={"Content-Type": "application/json", "X-Daolab-Secret": self.secret})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            try:
                err = json.loads(e.read())["error"]
                raise RunnerError(f"{path}: {e.code} {err['code']}: {err['message']}") from None
            except (ValueError, KeyError, TypeError):
                raise RunnerError(f"{path}: HTTP {e.code}") from None
        except (urllib.error.URLError, OSError) as e:
            raise RunnerError(f"{path}: api unreachable at {self.base}: "
                              f"{getattr(e, 'reason', e)}") from None

    def lease(self, reservation_id: int, role: str) -> str:
        return self.post("/internal/leases", {"reservation_id": reservation_id, "role": role})["ip"]

    def conflict(self, ip: str) -> str:
        return self.post("/internal/leases/conflict", {"ip": ip})["ip"]

    def vm_ip(self, reservation_id: int, role: str, ip: str) -> None:
        self.post("/internal/vm-ip", {"reservation_id": reservation_id, "role": role, "ip": ip})


class MockRunner:
    """Sleeps `step_sec` through every step and records it.

    ``fail={"deploy"}`` makes `deploy` fail at the `create_vms` step. ``fail={"cleanup"}``
    makes cleanup *look* fine while leaving residue behind, so `verify_clean` reports it
    every time — the way to exercise the quarantine path (plan/09 §13). ``fail={"health"}``
    keeps the per-reservation exporter (B-68) from ever starting, so the health badge stays
    `unknown`. When `exporter_factory` is set, a successful `deploy` starts an exporter and
    `cleanup` stops it.

    With an `api` (an InternalApi; get_runner passes one when DAOLAB_INTERNAL_SECRET is set)
    the deploy calls the real endpoints like deploy.yml does (B-44): `lease_ips` leases an
    address for every VM role of the reservation and `post_vm_ips` reports them through
    `/internal/vm-ip`, so the reservation shows its leased IPs. Without one it only sleeps.

    B-109c: `capture` writes a stand-in ciphertext to `fetch_to` and reports it like
    daolab-capture.py (``fail={"capture"}`` reports `refused`; ``empty_home = True`` reports
    `empty`); `wipe` runs only with ``allowed is True``. For a snapshot-enabled reservation
    `verify_clean` also checks the home: `home:lab` until it was wiped (or found empty).

    B-110: `stage` stands in for snapshot_stage.yml: with `dpu_root` set it copies the sealed
    file and daolab-restore.py into <dpu_root>/var/lib/daolab/restore (0700 dir, 0600 files), as
    the playbook does on the board, so a LocalTransport rooted there runs the real script;
    ``fail_stage = True`` makes it fail. `transport_for` returns `transport` (a test sets it;
    None means this runner can't reach a DPU).

    B-111b: for a snapshot-enabled reservation a saved capture also reports `profile` (None
    unless a test sets it). `replay` answers applied, or skipped when the profile's use case is
    not the booking's, as daolab-profile.py does.

    B-112b-2: `tripwire` answers "tripwire:ok"; with both `transport` and `dpu_root` set it runs
    the checker a test put on the fake DPU instead."""

    def __init__(self, step_sec: float = 0.0, fail: frozenset[str] = frozenset(),
                 sleep: Callable[[float], None] = time.sleep,
                 exporter_factory: Callable[[int], MockExporter] | None = None,
                 api: InternalApi | None = None):
        if step_sec < 0:
            raise RunnerError(f"DAOLAB_MOCK_STEP_SEC must be >= 0, got {step_sec}")
        self.step_sec = step_sec
        self.fail = frozenset(fail)
        self._sleep = sleep
        self._exporter_factory = exporter_factory
        self._exporters: dict[int, MockExporter] = {}
        self.api = api
        self.vms: set[str] = set()       # the "testbed": VM names a deploy created (B-73)
        self.empty_home = False          # B-109c: the capture finds the home equal to skel
        self.captured: list[str] = []    # public ids of the captures run (public, not secret)
        self.profile: dict | None = None  # B-111b: what an enabled setup's capture records
        self.wiped: set[int] = set()     # reservations whose home was wiped
        self.dpu_root: str | None = None  # B-110: where stage puts the files (None: nowhere)
        self.transport = None            # B-110: the DPU transport for restores
        self.owner_uid: int | None = None  # B-110: lab's uid on the fake DPU (default: ours)
        self.fail_stage = False
        self.staged: list[str] = []      # public ids staged
        self.unstaged: list[str] = []

    def _work(self, name: str, step: StepSink) -> None:
        self._sleep(self.step_sec)
        step(name)

    def _start_exporter(self, res: Mapping) -> None:
        if self._exporter_factory is None or "health" in self.fail:
            return
        rid = res["id"]
        if rid in self._exporters:
            return
        exporter = self._exporter_factory(rid)
        exporter.start()
        self._exporters[rid] = exporter

    def _stop_exporter(self, res: Mapping) -> None:
        exporter = self._exporters.pop(res["id"], None)
        if exporter is not None:
            exporter.stop()

    def close(self) -> None:
        """Stop every exporter this runner started (process teardown)."""
        for exporter in list(self._exporters.values()):
            exporter.stop()
        self._exporters.clear()

    def _api_step(self, name: str, res: Mapping, leased: dict) -> str | None:
        """The real work behind `lease_ips` / `post_vm_ips` when an api is wired (B-44).
        Returns the step detail; raises RunnerError when the API refuses."""
        if self.api is None:
            return None
        rid = res["id"]
        vm_roles = [v["role"] for v in _field(res, "vms", []) or [] if v.get("name")]
        if name == "lease_ips":
            for role in vm_roles:
                leased[role] = self.api.lease(rid, role)
        elif name == "post_vm_ips":
            for role, ip in leased.items():
                self.api.vm_ip(rid, role, ip)
        else:
            return None
        return ", ".join(f"{r}={ip}" for r, ip in leased.items()) or None

    def _vm_names(self, res: Mapping) -> set[str]:
        return {v["name"] for v in _field(res, "vms", []) or [] if v.get("name")}

    def tagged_vms(self) -> list[models.TaggedVm]:
        """B-73: every daolab-r<id>-* VM on the fake testbed, with its id (P-0d: mock_vm_id)."""
        return [models.TaggedVm(mock_vm_id(n), n) for n in sorted(self.vms)]

    def destroy_vms(self, ids: list[str], step: StepSink) -> RunResult:
        """B-73: destroy exactly the VMs with these ids (the orphan sweep; P-0d: by id, never by name)."""
        self._sleep(self.step_sec)
        wanted = set(ids)
        gone = sorted(n for n in self.vms if mock_vm_id(n) in wanted)
        self.vms.difference_update(gone)
        step("destroy_vms", "ok", ", ".join(gone) or None)
        return RunResult(ok=True)

    def deploy(self, res: Mapping, step: StepSink) -> RunResult:
        leased: dict[str, str] = {}
        for name in DEPLOY_STEPS:
            if "deploy" in self.fail and name == FAIL_AT_DEPLOY_STEP:
                self._sleep(self.step_sec)
                msg = "mock failure injected (DAOLAB_MOCK_FAIL=deploy)"
                step(name, "failed", msg)
                return RunResult(ok=False, error=f"{name}: {msg}")
            self._sleep(self.step_sec)
            try:
                detail = self._api_step(name, res, leased)
            except RunnerError as e:
                step(name, "failed", str(e))
                return RunResult(ok=False, error=f"{name}: {e}")
            step(name, "ok", detail)
            if name == "create_vms":
                self.vms.update(self._vm_names(res))
        self._start_exporter(res)
        return RunResult(ok=True)

    def cleanup(self, res: Mapping, step: StepSink) -> RunResult:
        for name in CLEANUP_STEPS:
            self._work(name, step)
        if "cleanup" not in self.fail:               # stubborn residue keeps its VMs
            self.vms.difference_update(self._vm_names(res))
        self._stop_exporter(res)
        return RunResult(ok=True)

    def probe(self, res: Mapping, step: StepSink) -> RunResult:
        for name in PROBE_STEPS:
            self._work(name, step)
        return RunResult(ok=True)

    def _residue(self, res: Mapping) -> tuple[str, ...]:
        """What the mock pretends is left behind with DAOLAB_MOCK_FAIL=cleanup: the
        reservation's VMs and leased addresses when the context lists them, else a stand-in
        VM and a DPU session."""
        if "cleanup" not in self.fail:
            return ()
        items = [residue_item("vm", v["name"]) for v in _field(res, "vms", []) or []
                 if v.get("name")]
        items += [residue_item("ip", ip) for ip in _field(res, "leases", []) or []]
        if not items:
            items = [residue_item("vm", models.vm_name(res["id"], "backend")),
                     residue_item("dpu_session", "lab")]
        return tuple(items)

    def reconcile(self, res: Mapping, step: StepSink) -> RunResult:
        """B-72: destroy leftovers directly. With DAOLAB_MOCK_FAIL=cleanup the residue is
        stubborn and survives it, so the quarantine path stays reachable (plan/09 §13)."""
        for name in RECONCILE_STEPS:
            self._work(name, step)
        if "cleanup" not in self.fail:
            self.vms.difference_update(self._vm_names(res))
        self._stop_exporter(res)
        return RunResult(ok=True)

    def capture(self, res: Mapping, step: StepSink, *, recipient: str, public_id: str,
                cap_bytes: int, fetch_to: str) -> tuple[RunResult, dict | None]:
        """B-109c: snapshot_capture.yml without a DPU."""
        if not snapshot_args_ok(recipient, public_id, cap_bytes, fetch_to):
            return RunResult(ok=False, error="snapshot capture: bad input"), None
        self._sleep(self.step_sec)
        self.captured.append(public_id)
        if "capture" in self.fail:
            msg = "mock failure injected (DAOLAB_MOCK_FAIL=capture)"
            step(CAPTURE_STEPS[0], "failed", msg)
            return (RunResult(ok=False, error=f"capture refused: tar_failed ({msg})"),
                    {"status": "refused", "reason": "tar_failed", "raw_bytes": 0,
                     "age_bytes": 0, "age_sha256": ""})
        if self.empty_home:
            step(CAPTURE_STEPS[0])
            step(CAPTURE_STEPS[1], "skipped")
            return RunResult(ok=True), {"status": "empty", "reason": "empty_home",
                                        "raw_bytes": 0, "age_bytes": 0, "age_sha256": ""}
        data = b"daolab-mock-sealed:" + public_id.encode() + os.urandom(16)
        fd = os.open(fetch_to, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        step(CAPTURE_STEPS[0])
        step(CAPTURE_STEPS[1])
        report = {"status": "saved", "reason": "ok", "raw_bytes": 10240, "age_bytes": len(data),
                  "age_sha256": hashlib.sha256(data).hexdigest()}
        if _field(res, "snapshot_enabled", False):
            report["profile"] = self.profile
        return RunResult(ok=True), report

    def wipe(self, res: Mapping, step: StepSink, *, allowed: bool) -> RunResult:
        """B-109c: home_wipe.yml without a DPU (the same gate: exactly True)."""
        self._sleep(self.step_sec)
        if allowed is not True:
            msg = "home wipe refused: not allowed by the engine"
            step(WIPE_STEPS[0], "failed", msg)
            return RunResult(ok=False, error=msg)
        self.wiped.add(res["id"])
        step(WIPE_STEPS[0])
        return RunResult(ok=True)

    def _restore_dir(self) -> str | None:
        return None if self.dpu_root is None else self.dpu_root.rstrip("/") + DPU_RESTORE_DIR

    def stage(self, res: Mapping, step: StepSink, *, public_id: str, src: str,
              age_sha256: str) -> tuple[RunResult, dict | None]:
        """B-110: snapshot_stage.yml without a DPU."""
        if not stage_args_ok(public_id, src, age_sha256):
            return RunResult(ok=False, error="snapshot stage: bad input"), None
        self._sleep(self.step_sec)
        self.staged.append(public_id)
        if self.fail_stage:
            step(STAGE_STEPS[0], "failed", "snapshot stage: failed")
            return RunResult(ok=False, error="snapshot stage: failed"), None
        d = self._restore_dir()
        if d is not None:
            os.makedirs(d, mode=0o700, exist_ok=True)
            os.chmod(d, 0o700)
            for source, name in ((src, f"{public_id}.age"),
                                 (RESTORE_SCRIPT, "daolab-restore.py")):
                with open(source, "rb") as fh:
                    data = fh.read()
                dst = os.path.join(d, name)
                if os.path.lexists(dst):
                    os.unlink(dst)
                fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "wb") as out:
                    out.write(data)
                os.chmod(dst, 0o600)
        step(STAGE_STEPS[0])
        uid = os.getuid() if self.owner_uid is None else self.owner_uid
        return RunResult(ok=True), {"staged": True, "owner_uid": uid}

    def unstage(self, res: Mapping, step: StepSink, *, public_id: str) -> RunResult:
        """B-110: snapshot_stage.yml with daolab_restore_unstage (best effort)."""
        if not SNAPSHOT_PUBLIC_ID_RE.fullmatch(public_id or ""):
            return RunResult(ok=False, error="snapshot stage: bad input")
        self.unstaged.append(public_id)
        d = self._restore_dir()
        if d is not None:
            for name in (f"{public_id}.age", "daolab-restore.py"):
                try:
                    os.unlink(os.path.join(d, name))
                except FileNotFoundError:
                    pass
        return RunResult(ok=True)

    def replay(self, res: Mapping, step: StepSink, *,
               profile: dict) -> tuple[RunResult, dict | None]:
        """B-111b: profile_replay.yml without a DPU (the use case check only)."""
        self._sleep(self.step_sec)
        same = profile["usecase"] == _field(res, "usecase")
        step(REPLAY_STEPS[0])
        return RunResult(ok=True), {"status": "applied" if same else "skipped",
                                    "reason": "ok" if same else "usecase_differs",
                                    "bound": 0, "unsafe": 0, "skipped": 0, "mismatch": 0}

    def transport_for(self, res: Mapping):
        if self.transport is None:
            raise RunnerError("this runner has no DPU transport")
        return self.transport

    def tripwire(self, res: Mapping, step: StepSink, *, mode: str,
                 data: bytes) -> tuple[int, bytes]:
        """B-112b-2: tripwire_stage.yml and the checker without a DPU."""
        _check_mode(mode)
        self._sleep(self.step_sec)
        if self.transport is not None and self.dpu_root is not None:
            return _run_checker(self.transport, mode, data)
        return 0, b"tripwire:ok\n"

    def verify_clean(self, res: Mapping, step: StepSink) -> RunResult:
        residue = self._residue(res)
        if _field(res, "snapshot_enabled", False):                 # B-109c, enabled setups only
            if not (self.empty_home or res["id"] in self.wiped):
                residue = residue + (residue_item("home", "lab"),)
            return self._verify_steps(residue, VERIFY_CLEAN_STEPS + (HOME_CHECK_STEP,), step)
        for name in VERIFY_CLEAN_STEPS:
            self._sleep(self.step_sec)
            found = [r for r in residue if CHECK_FOR_KIND.get(parse_residue(r)[0]) == name]
            if found:
                step(name, "failed", "; ".join(found))
            else:
                step(name)
        if residue:
            return RunResult(ok=False, error="residue found after cleanup", residue=residue)
        return RunResult(ok=True)

    def _verify_steps(self, residue: tuple[str, ...], steps, step: StepSink) -> RunResult:
        for name in steps:
            self._sleep(self.step_sec)
            found = [r for r in residue if CHECK_FOR_KIND.get(parse_residue(r)[0]) == name]
            if found:
                step(name, "failed", "; ".join(found))
            else:
                step(name)
        if residue:
            return RunResult(ok=False, error="residue found after cleanup", residue=residue)
        return RunResult(ok=True)


class AnsibleRunner:
    """The real backend (B-84): every procedure is a playbook under DAOLAB_PLAYBOOKS_DIR, run
    with ansible-runner against DAOLAB_INVENTORY.

      deploy        deploy.yml        (B-80)          cleanup     cleanup.yml   (B-82)
      probe         probe.yml         (verify only)   reconcile   reconcile.yml (B-72)
      verify_clean  verify_clean.yml  (B-70)          orphans     orphans.yml   (B-73)
      capture       snapshot_capture.yml (B-109)      wipe        home_wipe.yml (B-109)
      tripwire      tripwire_stage.yml (B-112b-2), then the checker over dputransport
      replay        profile_replay.yml (B-111b)

    Extra vars are the playbook contract (plan/04): the reservation context's scalars plus the
    structured `daolab_*` facts, the API URL + internal secret for the callbacks, and the
    lab-reachable collector for the agents. The environment comes from `ansible_env` (B-63),
    with the current job span as TRACEPARENT (B-62).

    Each job gets `<DAOLAB_ARTIFACTS_DIR>/job-<id>/`: ansible-runner's artifacts per playbook,
    and `job.log`, every playbook's output of the job in order - the engine records it as the
    job's log_path, so GET /jobs/{id} shows its tail. A task named `step: <name>` becomes a job
    step when it finishes; any failed task does too, and its message is the job error. Playbooks
    that report data (verify_clean, orphans) write JSON to `daolab_output_file`.

    `run` is ansible_runner.run, injectable for tests; ansible-runner is imported only when a
    playbook actually runs (`pip install -e .[ansible]`)."""

    PLAYBOOKS = {"deploy": "deploy.yml", "cleanup": "cleanup.yml", "probe": "probe.yml",
                 "verify_clean": "verify_clean.yml", "reconcile": "reconcile.yml",
                 "orphans": "orphans.yml", "snapshot_capture": "snapshot_capture.yml",
                 "home_wipe": "home_wipe.yml", "snapshot_stage": "snapshot_stage.yml",
                 "tripwire_stage": "tripwire_stage.yml", "profile_replay": "profile_replay.yml"}
    STEP_PREFIX = "step: "
    _DONE = {"runner_on_ok": "ok", "runner_on_skipped": "skipped",
             "runner_on_failed": "failed", "runner_on_unreachable": "failed"}

    def __init__(self, settings=None, run: Callable | None = None):
        self.s = settings or config.settings
        self._run = run
        _sweep_secret_files(max_age_sec=max(2 * int(getattr(self.s, "job_timeout_sec", 0) or 0), 3600))

    # ---- paths -----------------------------------------------------------------------
    def job_dir(self, job_id) -> str:
        return os.path.abspath(os.path.join(self.s.artifacts_dir, f"job-{job_id}"))

    def log_path_for(self, job_id) -> str:
        """Where the job's combined playbook output goes (the engine stores it on the job)."""
        return os.path.join(self.job_dir(job_id), "job.log")

    def _claim(self, root: str, res: Mapping) -> None:
        """job-<id>/ belongs to one job. A DB started afresh numbers its jobs from 1 again, so a
        directory another job of the same id left behind is moved aside (job-<id>.stale-<n>),
        never appended to; the job's retries find their own stamp and keep appending."""
        stamp = {"job_id": _field(res, "job_id"), "created_at": _field(res, "job_created_at")}
        marker = os.path.join(root, "job.json")
        if os.path.isdir(root):
            try:
                with open(marker, encoding="utf-8") as fh:
                    if json.load(fh) == stamp:
                        return
            except (OSError, ValueError):
                pass
            if os.listdir(root):
                n = 1
                while os.path.exists(f"{root}.stale-{n}"):
                    n += 1
                os.rename(root, f"{root}.stale-{n}")
        os.makedirs(root, exist_ok=True)
        with open(marker, "w", encoding="utf-8") as fh:
            json.dump(stamp, fh)

    # ---- the contract ------------------------------------------------------------------
    def extravars(self, res: Mapping) -> dict:
        get = lambda key, default=None: _field(res, key, default)            # noqa: E731
        return {
            "reservation_id": res["id"], "usecase": get("usecase"), "setup": get("setup"),
            "user": get("user"), "ssh_pubkey": get("ssh_pubkey"), "hw_class": get("hw_class") or "",
            "diy": bool(get("diy", False)), "templates": get("templates") or {},
            "daolab_members": get("members") or [], "daolab_roles": get("roles") or {},
            "daolab_verify": get("verify") or {}, "daolab_vms": get("vms") or [],
            "daolab_leases": get("leases") or [],
            "daolab_api_url": self.s.api_url.rstrip("/"),
            "daolab_otel_collector": self.s.otel_agent_endpoint,
            "daolab_app": dpu_app(get("roles") or {}) if not get("diy", False) else "none",
            "daolab_access_login": get("access_login") or "lab",
            # AUD-06: the generated password is not here (ansible-runner persists extravars);
            # _play passes it as daolab_access_password_file, a 0600 file for the run only
            "daolab_access_expires": get("access_expires") or "",
            "daolab_access_until": get("access_until") or 0,
            "daolab_deploy_vms": bool(self.s.deploy_vms),
            # the runbook playbooks' owner sign-off (VPP_ansible, dao-smartnic): one switch
            "allow_destructive_changes": bool(self.s.allow_destructive),
            "allow_launch": bool(self.s.allow_destructive),
            "allow_cleanup": bool(self.s.allow_destructive),
        }

    def _play(self, kind: str, playbook_key: str, res: Mapping | None, step: StepSink,
              extra: dict | None = None, files: Mapping[str, object] | None = None
              ) -> tuple[RunResult, object]:
        """Run one playbook; returns (result, the JSON it wrote to daolab_output_file).

        `files` maps an extra-var name to JSON data: each is written to a 0600 file in the runtime dir for
        the run and only its PATH is the extra var (P-0d: a playbook reads it with lookup('file'), so the
        data is never templated); the files are removed when the run ends, whatever happens."""
        from . import otel
        job_id = _field(res, "job_id") if res is not None else None
        root = self.job_dir(job_id if job_id is not None else "sweep")
        if job_id is not None:
            self._claim(root, res)
        os.makedirs(root, exist_ok=True)
        n = len([d for d in os.listdir(root) if d.startswith("run-")]) + 1
        pdd = os.path.join(root, f"run-{n}-{playbook_key}")
        out_file = os.path.join(pdd, "output.json")
        os.makedirs(pdd, exist_ok=True)
        ev = {**(self.extravars(res) if res is not None else {}),
              "daolab_output_file": out_file, **(extra or {})}
        failure: dict = {}
        log = open(os.path.join(root, "job.log"), "a", encoding="utf-8")

        def on_event(event: dict) -> bool:
            if event.get("stdout"):
                log.write(event["stdout"] + "\n")
                log.flush()
            state = self._DONE.get(event.get("event"))
            if state is None:
                return True
            data = event.get("event_data", {})
            task = (data.get("task") or "").strip()
            if state == "failed" and data.get("ignore_errors"):
                return True
            detail = None
            if state == "failed":
                r = data.get("res") or {}
                detail = str(r.get("msg") or r.get("stderr") or r.get("stdout") or "failed")[-500:]
                failure.update(task=task, msg=detail, host=data.get("host"))
            if task.startswith(self.STEP_PREFIX) or state == "failed":
                name = task[len(self.STEP_PREFIX):] if task.startswith(self.STEP_PREFIX) else task
                step(name, state, detail)
            return True

        run = self._run
        if run is None:
            import ansible_runner
            run = ansible_runner.run
        envvars = ansible_env(self.s, otel.traceparent())
        playbook_bin = ansible_playbook_path()
        if playbook_bin:
            # the engine runs as .venv/bin/python without the venv on PATH (systemd, dev.sh):
            # put the directory of the ansible-playbook installed next to it first on the PATH
            # ansible-runner resolves the command with (not `binary=`: that is raw mode)
            envvars["PATH"] = os.path.dirname(playbook_bin) + os.pathsep + os.environ.get("PATH", "")
        secret_path = None
        password_path = None
        data_paths: list[str] = []
        try:
            for var, data in (files or {}).items():
                path = _write_json_file(VM_IDS_FILE_PREFIX, data)
                data_paths.append(path)
                ev[var] = path
            if self.s.internal_secret:
                # F-5-1: the secret never goes into extravars (ansible-runner persists those in
                # env/extravars) or the environment; the playbooks read it from this 0600 file
                # (playbooks/group_vars/all.yml) and the file is removed when the run ends.
                secret_path = _write_secret_file(self.s.internal_secret)
                ev["daolab_internal_secret_file"] = secret_path
            password = _field(res, "access_password") if res is not None else None
            if password:
                # AUD-06: the same for the booking's generated password; the playbooks read it
                # from this 0600 file (group_vars/all.yml daolab_access_password)
                password_path = _write_runtime_file(ACCESS_PASSWORD_FILE_PREFIX, ".txt", password)
                ev["daolab_access_password_file"] = password_path
            r = run(private_data_dir=pdd, project_dir=os.path.abspath(self.s.playbooks_dir),
                    playbook=self.PLAYBOOKS[playbook_key],
                    inventory=os.path.abspath(self.s.inventory), extravars=ev,
                    envvars=envvars, event_handler=on_event, quiet=True, ident=kind,
                    # without a callback ansible-runner installs its own SIGTERM/SIGINT handlers
                    # for good, and the engine could no longer be stopped (systemctl stop, ^C)
                    cancel_callback=lambda: False,
                    # B-96 (mistakes.md P4): a hung playbook must not block the single engine;
                    # ansible-runner stops it after DAOLAB_JOB_TIMEOUT_SEC and reports "timeout"
                    **({"timeout": int(self.s.job_timeout_sec)}
                       if int(getattr(self.s, "job_timeout_sec", 0) or 0) > 0 else {}))
        finally:
            log.close()
            _remove_quietly(secret_path)
            _remove_quietly(password_path)
            for path in data_paths:
                _remove_quietly(path)
        ok = getattr(r, "status", None) == "successful" and getattr(r, "rc", 1) == 0
        error = None
        if getattr(r, "status", None) == "timeout":
            error = (f"{self.PLAYBOOKS[playbook_key]} ran longer than DAOLAB_JOB_TIMEOUT_SEC "
                     f"({self.s.job_timeout_sec}s) and was stopped")
        elif not ok:
            where = f"{failure['task']} on {failure['host']}: " if failure.get("task") else ""
            error = where + (failure.get("msg") or
                             f"{self.PLAYBOOKS[playbook_key]} {getattr(r, 'status', 'failed')} "
                             f"(rc={getattr(r, 'rc', None)})")
        output = None
        if os.path.exists(out_file):
            with open(out_file, encoding="utf-8") as fh:
                output = json.load(fh)
        return RunResult(ok=ok, error=error), output

    # ---- the runner interface ----------------------------------------------------------
    def deploy(self, res, step):
        return self._play("deploy", "deploy", res, step)[0]

    def cleanup(self, res, step):
        return self._play("cleanup", "cleanup", res, step)[0]

    def probe(self, res, step):
        return self._play("probe", "probe", res, step)[0]

    def reconcile(self, res, step):
        return self._play("reconcile", "reconcile", res, step)[0]

    def capture(self, res, step, *, recipient, public_id, cap_bytes, fetch_to):
        """B-109c: snapshot_capture.yml with exactly the four snapshot extra vars (S's PUBLIC
        recipient, the row's public_id, the raw cap, the controller fetch path); B-111b: for a
        snapshot-enabled setup it also records the device profile. Returns (result, the capture
        script's report or None)."""
        if not snapshot_args_ok(recipient, public_id, cap_bytes, fetch_to):
            return RunResult(ok=False, error="snapshot capture: bad input"), None
        return self._play("snapshot_capture", "snapshot_capture", res, step, extra={
            "daolab_snapshot_recipient": recipient, "daolab_snapshot_public_id": public_id,
            "daolab_snapshot_cap_bytes": int(cap_bytes), "daolab_snapshot_fetch_to": fetch_to,
            **({"daolab_profile_enabled": True} if _field(res, "snapshot_enabled", False) else {})})

    def wipe(self, res, step, *, allowed):
        """B-109c: home_wipe.yml; daolab_wipe_allowed is True only for exactly True."""
        return self._play("home_wipe", "home_wipe", res, step,
                          extra={"daolab_wipe_allowed": allowed is True})[0]

    def stage(self, res, step, *, public_id, src, age_sha256):
        """B-110: snapshot_stage.yml with exactly the three staging extra vars (the public id,
        the controller path of the sealed file, its expected sha256). Ciphertext only: S never
        goes through Ansible. Returns (result, {"staged": True, "owner_uid": n} or None)."""
        if not stage_args_ok(public_id, src, age_sha256):
            return RunResult(ok=False, error="snapshot stage: bad input"), None
        return self._play("snapshot_stage", "snapshot_stage", res, step, extra={
            "daolab_restore_public_id": public_id, "daolab_restore_src": src,
            "daolab_restore_sha256": age_sha256})

    def unstage(self, res, step, *, public_id):
        """B-110: remove what stage put on the DPU (after a staging or transport failure)."""
        if not SNAPSHOT_PUBLIC_ID_RE.fullmatch(public_id or ""):
            return RunResult(ok=False, error="snapshot stage: bad input")
        return self._play("snapshot_stage", "snapshot_stage", res, step, extra={
            "daolab_restore_public_id": public_id, "daolab_restore_unstage": True})[0]

    def replay(self, res, step, *, profile):
        """B-111b: profile_replay.yml. The profile is untrusted (the user was root on the board),
        so it goes as a 0600 file that is removed after the run; only its path is an extra var.
        The booking's use case and the owner's sign-off are the usual extra vars, as for a
        deploy. Returns (result, the replay's report or None)."""
        return self._play("profile_replay", "profile_replay", res, step,
                          files={"daolab_profile_file": profile})

    def transport_for(self, res):
        """B-110: ssh to the setup's DPU as the inventory says (dputransport.SshTransport)."""
        from . import dputransport
        return dputransport.SshTransport.from_inventory(
            os.path.abspath(self.s.inventory), dpu_member(res), self.s.ssh_known_hosts)

    def tripwire(self, res, step, *, mode, data):
        """B-112b-2: stage the checker again (the user was root), then run it with `data` on its
        stdin. Nothing but the fixed script path and the mode is an argument or extra var."""
        from . import tripwire
        _check_mode(mode)
        transport = self.transport_for(res)          # a bad inventory stops before the staging
        if not self._play("tripwire_stage", "tripwire_stage", res, step)[0].ok:
            raise tripwire.TripwireError("stage_failed")
        return _run_checker(transport, mode, data)

    def verify_clean(self, res, step):
        # B-109c: the home check only for a snapshot-enabled setup; otherwise today's extra vars
        extra = {"daolab_snapshot_enabled": True} if _field(res, "snapshot_enabled", False) else None
        result, residue = self._play("verify_clean", "verify_clean", res, step, extra=extra)
        residue = tuple(residue or ())
        if residue:
            return RunResult(ok=False, error=result.error or "residue found after cleanup",
                             residue=residue)
        return result                     # a run that could not verify is not clean either

    def tagged_vms(self):
        if not self.s.deploy_vms:                    # no VMs are made: no XCP-ng host to ask
            return []
        result, rows = self._play("orphans", "orphans", None, lambda *a, **k: None)
        if not result.ok:
            raise RunnerError(f"could not list the testbed's VMs: {result.error}")
        # P-0c: the source of the names; P-0d: and of the ids (a pair needs both valid)
        kept, bad_names, bad_ids = models.classify_tagged_vms(rows)
        if bad_names:
            log.warning("orphan sweep: dropped %d listed VM name(s) of an unexpected shape", bad_names)
        if bad_ids:
            log.warning("orphan sweep: dropped %d listed VM id(s) of an unexpected shape", bad_ids)
        return kept

    def destroy_vms(self, ids, step):
        # P-0d: XO ids only, never a name; the final chokepoint before the ids file orphans.yml reads.
        kept, bad_names, bad_ids = models.split_vm_ids_detail(ids)
        if bad_names:
            log.warning("orphan sweep: refused %d VM name(s) of an unexpected shape", bad_names)
        if bad_ids:
            log.warning("orphan sweep: refused %d VM id(s) of an unexpected shape", bad_ids)
        if not kept:
            dropped = bad_names + bad_ids
            return RunResult(ok=False, error=f"{dropped} VM id(s) refused, nothing to destroy")
        return self._play("orphans", "orphans", None, step, files={"daolab_vm_ids_file": kept})[0]


SECRET_FILE_PREFIX = "daolab-secret-"
VM_IDS_FILE_PREFIX = "daolab-vmids-"                 # P-0d: the orphan sweep's ids file
ACCESS_PASSWORD_FILE_PREFIX = "daolab-access-"       # AUD-06: the booking's generated password


def _runtime_dir() -> str:
    """Where the per-run secret file goes: DAOLAB_RUNTIME_DIR, else systemd's RUNTIME_DIRECTORY
    (RuntimeDirectory= gives a 0700 tmpfs dir), else the system temp dir. Point it at a 0700
    tmpfs directory in production."""
    d = os.environ.get("DAOLAB_RUNTIME_DIR") or os.environ.get("RUNTIME_DIRECTORY") or ""
    return d.split(":")[0] or tempfile.gettempdir()


def _write_runtime_file(prefix: str, suffix: str, text: str) -> str:
    """`text` in a new file in the runtime dir, mode 0600 (mkstemp: O_EXCL, owner only). Returns its path."""
    fd, path = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=_runtime_dir())
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
    except BaseException:
        _remove_quietly(path)
        raise
    return path


def _write_secret_file(secret: str) -> str:
    """The secret in a new 0600 file in the runtime dir (F-5-1). Returns its path."""
    return _write_runtime_file(SECRET_FILE_PREFIX, ".txt", secret)


def _write_json_file(prefix: str, data) -> str:
    """`data` as JSON in a new 0600 file in the runtime dir (P-0d: the ids file). Returns its path."""
    return _write_runtime_file(prefix, ".json", json.dumps(data))


def _remove_quietly(path: str | None) -> None:
    if path:
        try:
            os.unlink(path)
        except OSError:
            pass


def _sweep_secret_files(max_age_sec: int) -> None:
    """A run killed with SIGKILL never reaches its `finally`: drop secret (and P-0d ids, AUD-06
    access password) files older than `max_age_sec` (the engine runs one job at a time, so a fresh
    file may be in use)."""
    d = _runtime_dir()
    try:
        names = os.listdir(d)
    except OSError:
        return
    cutoff = time.time() - max_age_sec
    for name in names:
        if name.startswith((SECRET_FILE_PREFIX, VM_IDS_FILE_PREFIX, ACCESS_PASSWORD_FILE_PREFIX)):
            path = os.path.join(d, name)
            try:
                if os.stat(path).st_mtime < cutoff:
                    os.unlink(path)
            except OSError:
                pass


def ansible_playbook_path() -> str | None:
    """The ansible-playbook of this interpreter's environment (.venv/bin), else the one on PATH."""
    import shutil
    import sys
    here = os.path.join(os.path.dirname(sys.executable), "ansible-playbook")
    if os.access(here, os.X_OK):
        return here
    return shutil.which("ansible-playbook")


def dpu_app(roles: Mapping) -> str:
    """The DAO app of a use case's `on: dpu` role (selects playbooks/apps/<app>/), or "none"."""
    for spec in (roles or {}).values():
        if isinstance(spec, Mapping) and spec.get("on") == "dpu" and spec.get("app"):
            return str(spec["app"])
    return "none"


ANSIBLE_SERVICE_NAME = "daolab-ansible"


def ansible_env(settings=None, traceparent: str | None = None) -> dict[str, str]:
    """The environment of an ansible-playbook run (B-63, used by the ansible runner, B-84).

    Always points ANSIBLE_CONFIG at playbooks/ansible.cfg. With DAOLAB_OTEL_ENDPOINT set it
    also switches on the community.general.opentelemetry callback (DAOLAB_ANSIBLE_OTEL=true),
    tells it where the collector is, and passes the job span's TRACEPARENT (B-62), so each
    Ansible task becomes a child span of the job. With the endpoint unset nothing OTel is set
    and the callback stays off."""
    from . import otel
    s = settings or config.settings
    env = {"ANSIBLE_CONFIG": os.path.join(s.playbooks_dir, "ansible.cfg"),
           "ANSIBLE_NOCOLOR": "1", "ANSIBLE_RETRY_FILES_ENABLED": "0"}
    become_file = (getattr(s, "become_password_file", "") or "").strip()
    if become_file:                 # sudo password for the runbooks' account, never on argv / in logs
        env["ANSIBLE_BECOME_PASSWORD_FILE"] = os.path.abspath(os.path.expanduser(become_file))
    # B-93: the VM tasks' Xen Orchestra client (service/xo.py) reads these; the token stays in
    # its file, never on argv / in extra vars / in logs
    xo_url = (getattr(s, "xo_url", "") or "").strip()
    if xo_url:
        env["DAOLAB_XO_URL"] = xo_url
    xo_token = (getattr(s, "xo_token_file", "") or "").strip()
    if xo_token:
        env["DAOLAB_XO_TOKEN_FILE"] = os.path.abspath(os.path.expanduser(xo_token))
    endpoint = (s.otel_endpoint or "").strip()
    if not endpoint:
        return env
    target, insecure = otel._grpc_target(endpoint)
    env.update({
        "DAOLAB_ANSIBLE_OTEL": "true",
        "OTEL_SERVICE_NAME": ANSIBLE_SERVICE_NAME,
        "OTEL_EXPORTER_OTLP_ENDPOINT": ("http://" if insecure else "https://") + target,
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "grpc",
        "OTEL_EXPORTER_OTLP_INSECURE": "true" if insecure else "false",
    })
    if traceparent:
        env["TRACEPARENT"] = traceparent
    return env


def get_runner(settings=None) -> Runner:
    """The backend named by DAOLAB_RUNNER (`settings` defaults to the live config)."""
    s = settings or config.settings
    if s.runner == "mock":
        # B-68: only run the fake exporters when the telemetry stack is switched on, so a
        # plain `DAOLAB_RUNNER=mock` (and the tests) stay side-effect free (plan/09 §13).
        def exporter_factory(rid: int) -> MockExporter:
            return MockExporter(rid, targets_dir=OTEL_TARGETS_DIR)

        factory: Callable[[int], MockExporter] | None = None
        if (s.otel_endpoint or "").strip():
            factory = exporter_factory
        # B-44: with the internal secret set (dev.sh writes one) the mock deploy leases its
        # addresses and posts its VM IPs through the real API, like deploy.yml.
        api = InternalApi(s.api_url, s.internal_secret) if s.internal_secret else None
        return MockRunner(step_sec=s.mock_step_sec, fail=parse_mock_fail(s.mock_fail),
                          exporter_factory=factory, api=api)
    if s.runner == "ansible":
        return AnsibleRunner()
    raise RunnerError(f"unknown DAOLAB_RUNNER {s.runner!r}; expected one of {RUNNER_NAMES}")


def job_sink(conn, job_id: int) -> StepSink:
    """A step sink that records every step on the job row (it must be `running`)."""
    def step(name: str, state: str = "ok", detail: str | None = None) -> None:
        models.append_job_step(conn, job_id, name, state, detail)
    return step


def method_for(runner: Runner, kind: str):
    """The runner function that executes a job of this kind."""
    if kind == "deploy":
        return runner.deploy
    if kind == "cleanup":
        return runner.cleanup
    if kind == "health_probe":
        return runner.probe
    if kind == "reconcile":
        return runner.reconcile
    if kind == "restore":                            # B-110: the engine drives the steps
        stage = getattr(runner, "stage", None)
        if not callable(stage):
            raise RunnerError("this runner cannot restore (no stage)")
        return stage
    raise RunnerError(f"unknown job kind {kind!r}")
