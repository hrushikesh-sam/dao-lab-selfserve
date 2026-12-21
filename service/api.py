"""FastAPI service: catalog / pools / setups / users / reservations + internal
VM-IP callback; serves dashboard/. Views over the DB only — YAML is read by
`daolab sync` (catalog.py), never by request handlers."""
import asyncio
import base64
import binascii
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import sqlite3
import string
import tempfile
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict

from . import (access, agecli, approvals, challenges, config, hostcheck, ipam, keys, migrations,
               models, otel, scheduler, snapshot_holds, snapshots, tickets)
from . import health as health_eval     # `health` is the liveness route below

logging.basicConfig(level=getattr(logging, config.settings.log_level.upper(), logging.INFO))
log = logging.getLogger("daolab.api")

@asynccontextmanager
async def _lifespan(_app: FastAPI):
    startup_checks()
    yield

app = FastAPI(title="daolab", docs_url=None, redoc_url=None, lifespan=_lifespan)

otel.setup_tracing(app, "daolab-api")

# ---- error layer -----------------------------------------------------------

class DaolabError(Exception):
    def __init__(self, code: str, http_status: int, message: str, detail: dict | None = None):
        super().__init__(message)
        self.code, self.http_status, self.message = code, http_status, message
        self.detail = detail or {}

@app.exception_handler(DaolabError)
async def daolab_error_handler(request: Request, exc: DaolabError):
    return JSONResponse(status_code=exc.http_status, content={
        "error": {"code": exc.code, "message": exc.message, "detail": exc.detail}})

@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    first = exc.errors()[0] if exc.errors() else {}
    loc = ".".join(str(p) for p in first.get("loc", []) if p != "body")
    msg = str(first.get("msg", "invalid request"))
    if "nonce" in msg.lower() and "nonce" not in loc.lower():
        msg = "nonce_b64: invalid"
    msg = f"{loc}: {msg}" if loc else msg
    return JSONResponse(status_code=422, content={
        "error": {"code": "validation_error", "message": msg, "detail": {}}})

@app.exception_handler(Exception)
async def internal_error_handler(request: Request, exc: Exception):
    log.exception("unhandled error on %s %s", request.method, request.url.path)
    return JSONResponse(status_code=500, content={
        "error": {"code": "internal_error", "message": "internal error", "detail": {}}})

# ---- auth dependencies -----------------------------------------------------

def db_conn():
    conn = models.connect(config.settings.db_path)
    try:
        yield conn
    finally:
        conn.close()

def startup_checks(conn: sqlite3.Connection | None = None) -> None:
    own = conn is None
    if own:
        conn = models.connect(config.settings.db_path)
    try:
        have, want = migrations.current_version(conn), migrations.latest_version()
        if have != want:
            raise RuntimeError(
                f"error: database schema is v{have} but this checkout expects v{want}; "
                "run `daolab init` first")
        try:
            migrations.refuse_reverted_schema(conn)
        except migrations.RevertedSchema as exc:
            raise RuntimeError(f"error: {exc}") from None
        if hostcheck.snapshots_in_use(conn):
            hostcheck.require_safe_swap()
    finally:
        if own:
            conn.close()

def current_user(authorization: str | None = Header(None),
                conn: sqlite3.Connection = Depends(db_conn)) -> sqlite3.Row:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise DaolabError("unauthorized", 401, "missing bearer token")
    token_hash = hashlib.sha256(authorization[len("Bearer "):].encode()).hexdigest()
    user = models.user_by_token_hash(conn, token_hash)
    if user is None:
        raise DaolabError("unauthorized", 401, "invalid bearer token")
    if not user["enabled"]:
        raise DaolabError("forbidden", 403, "user disabled", {"reason": "user_disabled"})
    # B-101 (J13): a token past its expiry is refused like an unknown one
    exp = user["token_expires_at"]
    if exp is not None and models.utcnow() >= exp:
        raise DaolabError("unauthorized", 401, "token expired; ask an admin for a new one",
                          {"reason": "token_expired", "expired_at": exp})
    return user

def require_admin(request: Request, user: sqlite3.Row = Depends(current_user)) -> sqlite3.Row:
    if user["role"] != "admin":
        raise DaolabError("forbidden", 403,
                          f"admin role required for {request.method} {request.url.path}",
                          {"required_role": "admin"})
    return user

def require_internal(x_daolab_secret: str | None = Header(None)) -> None:
    secret = config.settings.internal_secret
    if not secret or not x_daolab_secret or not hmac.compare_digest(x_daolab_secret, secret):
        raise DaolabError("unauthorized", 401, "invalid or missing X-Daolab-Secret")

# ---- request models --------------------------------------------------------

class ReservationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    usecase: str
    mode: Literal["asap", "at"] = "asap"
    start_at: str | None = None
    hours: int | None = None
    setup: str | None = None
    templates: dict[str, str] | None = None
    # How the owner gets in (the dashboard's Deploy dialog): absent -> their registered key;
    # a public key (one per line) -> that key; "" -> no key, a generated password instead.
    ssh_pubkey: str | None = None

class VmIpCallback(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reservation_id: int
    role: str
    ip: str

class LeaseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reservation_id: int
    role: str

class LeaseConflict(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ip: str

class ForceClean(BaseModel):
    model_config = ConfigDict(extra="forbid")
    skip_verify: bool = False

class UserPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool

class SetupSnapshots(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool

class KeyEnroll(BaseModel):
    model_config = ConfigDict(extra="forbid")
    recipient: str

class ApprovalCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["lost_key_reset", "home_discard", "tripwire_accept", "tripwire_rebaseline"]
    target_ref: str

class ChallengeCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    purpose: Literal["rotate", "delete", "cancel_delete", "discard_home"]
    target_ref: str

class ChallengeAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    challenge_id: int
    nonce_b64: str


class RotationConfirm(BaseModel):
    model_config = ConfigDict(extra="forbid")
    challenge_id: int
    nonce_b64: str
    fingerprint: str


AGE_FILE_HEADER = b"age-encryption.org/v1\n"       # binary age output starts with this line


class SnapshotKeyAgeUpload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key_age_b64: str
    key_id: int

class RestoreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    public_id: str
    s_b64: str          # S; decoded and checked in the handler, never echoed (B-108b)

# ---- access: SSH key or generated password ----------------------------------

_PASSWORD_CHARS = string.ascii_letters + string.digits
_LIVE = ("ready", "active")

def _deploy_access(given: str | None) -> tuple[str | None, str | None]:
    """(ssh_pubkey, access_password) to store for a new reservation. Keys are checked line by
    line; a blank answer means "give me a password" (16 random letters and digits)."""
    if given is None:
        return None, None                             # the owner's registered key
    lines = models.ssh_key_lines(given)               # `\n` / `\r\n` separate keys, nothing else
    if not lines:
        return None, "".join(secrets.choice(_PASSWORD_CHARS) for _ in range(16))
    if len(lines) > 5 or len(given) > 8192:
        raise DaolabError("validation_error", 422, "ssh_pubkey: at most 5 keys")
    bad = [i for i, ln in enumerate(lines, 1) if not models.ssh_key_line_ok(ln)]
    if bad:
        # Not echoed back: the line is user text and may carry control characters.
        raise DaolabError("validation_error", 422,
                          f"ssh_pubkey: line {bad[0]} is not an SSH public key",
                          {"hint": "paste the contents of ~/.ssh/id_ed25519.pub (plain ASCII "
                                   "comment, no braces), or leave it empty to get a password"})
    return "\n".join(lines), None

def _key_label(keys: str) -> str | None:
    """`ssh-ed25519 …alice@laptop` for display (type + comment, never the whole key)."""
    first = (keys or "").strip().splitlines()[:1]
    if not first:
        return None
    parts = first[0].split()
    return f"{parts[0]} …{parts[2] if len(parts) > 2 else parts[1][-8:]}"

def _access_object(conn, row, user) -> dict | None:
    """How the owner logs into the DPU: `ssh lab@<static address>` plus their key or the
    generated password. The password is only shown while the slot is live; this object is
    only ever served to the owner or an admin (B-54)."""
    dpu = conn.execute("SELECT * FROM resources WHERE setup_id = ? AND kind = 'dpu' "
                       "ORDER BY name LIMIT 1", (row["setup_id"],)).fetchone()
    if dpu is None or row["diy"]:
        return None
    host = dpu["address"] or dpu["name"]
    password_mode = row["access_password"] is not None
    live = row["state"] in _LIVE
    return {"login": models.ACCESS_LOGIN, "host": host,
            "ssh": f"ssh {models.ACCESS_LOGIN}@{host}", "live": live,
            "auth": "password" if password_mode else "ssh-key",
            "password": row["access_password"] if (password_mode and live) else None,
            "key": None if password_mode else _key_label(models.access_keys(row, user))}

# ---- serializers -----------------------------------------------------------

def _sched_config() -> scheduler.SchedConfig:
    return scheduler.SchedConfig.from_settings(config.settings)

def _node_id(name: str) -> str:
    return "n_" + re.sub(r"[^a-z0-9_]", "_", str(name).lower())

def _label(*lines) -> str:
    return "<br/>".join(str(line) for line in lines if line).replace('"', "'")

def _reservation_diagram(conn, row, user, uc) -> str | None:
    """Mermaid topology of the provisioned reservation, generated from data only
    (use-case roles + vms rows + setup links) so the frontend stays topology-free."""
    vms = models.vms_for_reservation(conn, row["id"])
    if not vms:
        return None
    by_role = {v["role"]: v for v in vms}
    dpu_addr = _dpu_address(conn, row["setup_id"])
    roles = models.from_json(uc["roles"]) if uc["roles"] else {}
    lines = ["graph LR"]
    if roles:
        dpu_role = next((r for r, s in roles.items() if s.get("on") == "dpu"), None)
        for rname, spec in roles.items():
            vm = by_role.get(rname)
            ip = vm["ip"] if vm else None
            if spec.get("on") == "dpu":
                ip = ip or dpu_addr                       # DPUs are static
                label = _label(f"{rname} · {spec.get('app', 'app')}", "on the OCTEON DPU",
                               ip or "no IP yet")
            else:
                label = _label(f"{rname} VM · {(vm['host'] if vm else spec.get('on'))}",
                               vm["name"] if vm else spec.get("vm"),
                               f"ssh {user['username']}@{ip}" if ip else
                               ("no IP yet" if config.settings.deploy_vms else "not provisioned"))
            lines.append(f'  {_node_id(rname)}["{label}"]')
        upstream = roles.get(dpu_role, {}).get("upstream") if dpu_role else None
        for rname, spec in roles.items():
            if spec.get("on") == "dpu" or not dpu_role:
                continue
            if rname == upstream:
                edge = f"upstream · {spec.get('connect', '')}".strip(" ·")
                lines.append(f'  {_node_id(dpu_role)} -->|"{edge}"| {_node_id(rname)}')
            else:
                lines.append(f'  {_node_id(rname)} -->|"{spec.get("connect", "link")}"| {_node_id(dpu_role)}')
    else:                                                 # diy: nodes per VM, edges from setup links
        setup = conn.execute("SELECT * FROM setups WHERE id = ?", (row["setup_id"],)).fetchone()
        host_of = {m["name"]: m["host"] for m in models.setup_members(conn, row["setup_id"])}
        vm_on_host: dict = {}
        for v in vms:
            vm_on_host.setdefault(v["host"], v)
        for v in vms:
            label = _label(f"{v['role']} · {v['host']}", v["name"],
                           f"ssh {user['username']}@{v['ip']}" if v["ip"] else "no IP yet")
            lines.append(f'  {_node_id(v["role"])}["{label}"]')
        for link in models.from_json(setup["links"]):
            va = vm_on_host.get(host_of.get(link["a"].split(".", 1)[0]))
            vb = vm_on_host.get(host_of.get(link["b"].split(".", 1)[0]))
            if va and vb and va["role"] != vb["role"]:
                lines.append(f'  {_node_id(va["role"])} ---|"{link["capability"]}"| {_node_id(vb["role"])}')
    return "\n".join(lines)

def _dpu_address(conn, setup_id: int) -> str | None:
    """The static management address of the setup's DPU (resources.address, from the
    inventory), or None."""
    dpu = conn.execute("SELECT address FROM resources WHERE setup_id = ? AND kind = 'dpu' "
                       "ORDER BY name LIMIT 1", (setup_id,)).fetchone()
    return dpu["address"] if dpu else None

def reservation_object(conn, row) -> dict:
    user = models.user_by_id(conn, row["user_id"])
    uc = conn.execute("SELECT * FROM usecases WHERE id = ?", (row["usecase_id"],)).fetchone()
    setup = conn.execute("SELECT name FROM setups WHERE id = ?", (row["setup_id"],)).fetchone()
    vms = []
    password_mode = row["access_password"] is not None
    dpu_addr = _dpu_address(conn, row["setup_id"])
    for vm in models.vms_for_reservation(conn, row["id"]):
        vm = dict(vm)
        if not vm["name"] and not vm["ip"]:              # the on: dpu role - DPUs are static
            vm["ip"] = dpu_addr
        ssh = None
        if vm["ip"] and vm["name"]:                       # on: dpu roles have no VM, no ssh
            ssh = f"ssh {user['username']}@{vm['ip']}"
        vms.append({"role": vm["role"], "host": vm["host"], "template": vm["template"],
                    "name": vm["name"], "ip": vm["ip"], "ssh": ssh,
                    "username": user["username"] if vm["name"] else None,
                    "auth": (("password" if password_mode else "ssh-key") if vm["name"] else None),
                    "password": (row["access_password"] if (vm["name"] and password_mode
                                                             and row["state"] in _LIVE) else None)})
    return {
        "id": row["id"], "user": user["username"], "usecase": uc["name"],
        "setup": setup["name"], "state": row["state"], "diy": bool(row["diy"]),
        "requested_start_at": row["requested_start_at"], "start_at": row["start_at"],
        "end_at": row["end_at"], "shifted": row["start_at"] != row["requested_start_at"],
        "failure_reason": row["failure_reason"],
        "vms": vms, "diagram": _reservation_diagram(conn, row, user, uc),
        # DAOLAB_DEPLOY_VMS off: only the DPU is deployed; the use case's VMs are listed but
        # nothing creates them, so the dashboard says so instead of "waiting for IP"
        "vms_provisioned": bool(config.settings.deploy_vms),
        "leases": [{"role": l["role"], "ip": l["ip"], "state": l["state"]}
                   for l in models.ip_leases_for_reservation(conn, row["id"])
                   if l["state"] != "released"],
        "health": _health_summary(conn, row["id"]),
        "access": _access_object(conn, row, user),
        "job": _latest_job_summary(conn, row["id"]),
        "created_at": row["created_at"], "updated_at": row["updated_at"],
    }

def _latest_job_summary(conn, res_id: int) -> dict | None:
    """The reservation's most recent job, for the card's progress line."""
    jobs = models.jobs_for_reservation(conn, res_id)
    if not jobs:
        return None
    j = jobs[-1]
    steps = models.job_steps(j)
    return {"id": j["id"], "kind": j["kind"], "state": j["state"], "attempt": j["attempt"],
            "error": j["error"], "steps": len(steps),
            "last_step": steps[-1] if steps else None}

def _health_summary(conn, res_id: int) -> dict | None:
    """The engine's latest verdict (B-67) for the card's badge; None until it has one."""
    snap = models.health_snapshot(conn, res_id)
    if snap is None:
        return None
    return {"verdict": snap["verdict"], "reason": snap["reason"],
            "evaluated_at": snap["evaluated_at"], "changed_at": snap["changed_at"]}

def reservation_summary(conn, row) -> dict:
    user = models.user_by_id(conn, row["user_id"])
    uc = conn.execute("SELECT name FROM usecases WHERE id = ?", (row["usecase_id"],)).fetchone()
    return {"id": row["id"], "user": user["username"], "usecase": uc["name"],
            "state": row["state"], "start_at": row["start_at"], "end_at": row["end_at"]}

def user_object(row) -> dict:
    return {"id": row["id"], "username": row["username"], "role": row["role"],
            "enabled": bool(row["enabled"]), "created_at": row["created_at"]}

_LOG_TAIL_BYTES = 8192

def _log_tail(path: str | None) -> str | None:
    """The last few KB of a job's playbook log (plan/09 §4); None when there is no log yet."""
    if not path:
        return None
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - _LOG_TAIL_BYTES))
            return fh.read().decode("utf-8", "replace")
    except OSError:
        return None

def job_object(job) -> dict:
    """The canonical job shape (plan/09 §4), returned by the cleanup/redeploy responses and
    GET /jobs/{id}: state, parsed steps, trace_id and the playbook log tail."""
    return {
        "id": job["id"], "reservation_id": job["reservation_id"], "kind": job["kind"],
        "state": job["state"], "attempt": job["attempt"], "trace_id": job["trace_id"],
        "log_path": job["log_path"], "log_tail": _log_tail(job["log_path"]),
        "error": job["error"], "steps": models.job_steps(job),
        "started_at": job["started_at"], "finished_at": job["finished_at"],
        "created_at": job["created_at"], "updated_at": job["updated_at"],
    }

_TERMINAL_RESERVATION_STATES = ("released", "failed")
_EVENTS_POLL_SEC = 1.0
_EVENTS_MAX_SEC = 900.0
_EVENTS_HEARTBEAT_SEC = 15.0        # AUD-16: a ": ping" comment after this long with no frame
_EVENTS_PING = ": ping\n\n"

def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"

def _events_poll(res_id: int):
    """One poll of the stream on its own short-lived connection (opened the way db_conn opens
    one) that is closed before the rows are handed back: (reservation dict | None, jobs)."""
    conn = models.connect(config.settings.db_path)
    try:
        row = models.reservation_by_id(conn, res_id)
        if row is None:
            return None, []
        jobs = [(job["id"], job["kind"], models.job_steps(job))
                for job in models.jobs_for_reservation(conn, res_id)]
        return dict(row), jobs
    finally:
        conn.close()

async def _reservation_events(res_id: int, request: Request | None = None):
    """Yield SSE frames for a reservation: its state, then every job step as it lands
    (plan/09 §4). AUD-16: no DB connection is held between polls, a heartbeat comment keeps
    proxies from timing the stream out, and it ends when the client disconnects, when the
    reservation reaches a terminal state, or after `_EVENTS_MAX_SEC`."""
    seen_steps: set[tuple[int, int]] = set()
    last_state = None
    last_sent = time.monotonic()
    deadline = last_sent + _EVENTS_MAX_SEC
    while True:
        if request is not None and await request.is_disconnected():
            return
        row, jobs = await run_in_threadpool(_events_poll, res_id)
        if row is None:                                   # deleted under us
            return
        frames = []
        if row["state"] != last_state:
            last_state = row["state"]
            frames.append(_sse("state", {"id": res_id, "state": row["state"],
                                         "start_at": row["start_at"], "end_at": row["end_at"]}))
        for job_id, kind, steps in jobs:
            for idx, step in enumerate(steps):
                key = (job_id, idx)
                if key in seen_steps:
                    continue
                seen_steps.add(key)
                frames.append(_sse("step", {"job_id": job_id, "kind": kind, **step}))
        if not frames and time.monotonic() - last_sent >= _EVENTS_HEARTBEAT_SEC:
            frames.append(_EVENTS_PING)
        for frame in frames:
            yield frame
        if frames:
            last_sent = time.monotonic()
        if last_state in _TERMINAL_RESERVATION_STATES:
            return
        if time.monotonic() >= deadline:
            return
        await asyncio.sleep(_EVENTS_POLL_SEC)

# ---- routes ----------------------------------------------------------------

@app.get("/health")
def health():
    return {"status": "ok"}

@app.get("/whoami")
def whoami(user: sqlite3.Row = Depends(current_user)):
    return {"id": user["id"], "username": user["username"], "role": user["role"],
            "created_at": user["created_at"], "ssh_pubkey": user["ssh_pubkey"],
            "token_expires_at": user["token_expires_at"]}

def _deployable(uc) -> bool:
    """A use case the dashboard may deploy: it has a YAML and DAOLAB_DEPLOYABLE (when set)
    names it. The others stay in the catalog, as "coming soon"."""
    allowed = config.settings.deployable
    return uc["yaml_path"] is not None and (not allowed or uc["name"] in allowed)

@app.get("/usecases")
def usecases(user: sqlite3.Row = Depends(current_user),
             conn: sqlite3.Connection = Depends(db_conn)):
    now = datetime.now(timezone.utc)
    setups = [{"id": s["id"], "name": s["name"],
               "capabilities": models.from_json(s["capabilities"]),
               "members": [{"name": m["name"], "kind": m["kind"], "host": m["host"],
                            "address": m["address"]}
                           for m in models.setup_members(conn, s["id"])],
               "links": models.from_json(s["links"]), "diagram": s["diagram"]}
              for s in models.list_setups(conn)]
    out = []
    for uc in models.list_usecases(conn):
        row = {"name": uc["name"], "description": uc["description"], "variant": uc["variant"],
               "status": "active" if uc["yaml_path"] else "planned",
               "doc_url": uc["doc_url"], "doc_summary": uc["doc_summary"],
               "requires": models.from_json(uc["requires"]), "hw_class": uc["hw_class"],
               "roles": models.from_json(uc["roles"]) if uc["roles"] else {},
               "setups": [],
               "available": False, "reason": None, "missing": [], "next_free_at": None,
               "deployable": _deployable(uc),
               # the DPU login a deploy hands out (the Deploy dialog says so up front); diy has none
               "dpu_login": None if uc["name"] == "diy" else models.ACCESS_LOGIN}
        if uc["yaml_path"] is None:
            row["reason"] = "no_yaml"
        elif not row["deployable"]:
            row["reason"] = "not_enabled"
        else:
            requires = set(models.from_json(uc["requires"]))
            candidates = [s for s in setups if requires <= set(s["capabilities"])]
            row["setups"] = [{k: s[k] for k in ("name", "capabilities", "members", "links", "diagram")}
                             for s in candidates]
            if not candidates:
                best = min(setups, key=lambda s: (len(requires - set(s["capabilities"])), s["name"]),
                           default=None)
                row["reason"] = "unmet_capability"
                row["missing"] = sorted(requires - set(best["capabilities"])) if best else sorted(requires)
            else:
                nfa = scheduler.next_free_at(conn, uc["name"], now, _sched_config())
                if nfa is None:
                    row["reason"] = "no_free_slot"
                else:
                    row["available"] = True
                    row["next_free_at"] = models.format_ts(nfa)
        out.append(row)
    return out

@app.get("/pools")
def pools(user: sqlite3.Row = Depends(require_admin),
          conn: sqlite3.Connection = Depends(db_conn)):
    out = []
    for pool in conn.execute("SELECT * FROM pools ORDER BY name").fetchall():
        setups = [s["name"] for s in conn.execute(
            "SELECT name FROM setups WHERE pool_id = ? ORDER BY name", (pool["id"],))]
        out.append({"id": pool["id"], "name": pool["name"], "setups": setups})
    return out

@app.get("/setups")
def setups(user: sqlite3.Row = Depends(require_admin),
           conn: sqlite3.Connection = Depends(db_conn)):
    out = []
    for s in models.list_setups(conn):
        pool = conn.execute("SELECT name FROM pools WHERE id = ?", (s["pool_id"],)).fetchone()
        members = [{"name": m["name"], "kind": m["kind"],
                    "capabilities": models.from_json(m["capabilities"]),
                    "host": m["host"], "hw_class": m["hw_class"]}
                   for m in models.setup_members(conn, s["id"])]
        hold = models.held_by(conn, s["id"])
        out.append({
            "id": s["id"], "name": s["name"], "pool": pool["name"],
            "capabilities": models.from_json(s["capabilities"]),
            "members": members, "links": models.from_json(s["links"]),
            "diagram": s["diagram"],
            "availability": s["availability"],
            "snapshot_enabled": bool(s["snapshot_enabled"]) if "snapshot_enabled" in s.keys() else None,
            "held_by": reservation_summary(conn, hold) if hold else None,
            "queue": [reservation_summary(conn, r) for r in models.queued_for(conn, s["id"])],
            "dirty": [_dirty_object(conn, r) for r in models.dirty_reservations(conn, s["id"])],
        })
    return out

def _dirty_object(conn, row) -> dict:
    """A reservation whose residue is not cleared, with what its last cleanup / reconcile
    found: the admin.html quarantine banner (plan/09 §9)."""
    last = [j for j in models.jobs_for_reservation(conn, row["id"])
            if j["kind"] in ("cleanup", "reconcile")]
    job = last[-1] if last else None
    return {**reservation_summary(conn, row),
            "residue_job": job["id"] if job else None,
            "residue": job["error"] if job else None}

def _residue_has_tripwire(conn, row) -> bool:
    return "tripwire:" in (_dirty_object(conn, row)["residue"] or "")

@app.get("/availability")
def availability(usecase: str,
                 from_: str | None = Query(None, alias="from"),
                 to: str | None = Query(None, alias="to"),
                 user: sqlite3.Row = Depends(current_user),
                 conn: sqlite3.Connection = Depends(db_conn)):
    """Busy windows for the date picker (plan/09 §4). Each window is a live reservation's
    blocked interval ``[start - lead, end + cleanup)`` on a capable setup overlapping the
    ``[from, to)`` range — the same interval `place` tests, so the picker greys exactly the
    slots the scheduler would refuse; the gaps are the free windows. The owner is exposed
    only to admins, everyone else sees a boolean `mine` instead."""
    now = datetime.now(timezone.utc)
    uc = models.usecase_by_name(conn, usecase)
    if uc is None:
        raise DaolabError("not_found", 404, f"unknown use case: {usecase}", {"usecase": usecase})
    start = _parse_start(from_, now)
    end = _parse_start(to, start + timedelta(hours=config.settings.sched_horizon_hours))
    if end <= start:
        raise DaolabError("validation_error", 422, "to: must be after from")
    requires = set(models.from_json(uc["requires"]))
    admin = user["role"] == "admin"
    windows = []
    for setup in models.list_setups(conn):
        if not requires <= set(models.from_json(setup["capabilities"])):
            continue
        for b0, b1, rid in scheduler.busy_windows(conn, setup["id"], start, end, _sched_config()):
            r = models.reservation_by_id(conn, rid)
            window = {"setup": setup["name"], "start_at": r["start_at"], "end_at": r["end_at"],
                      "blocked_start_at": models.format_ts(b0),
                      "blocked_end_at": models.format_ts(b1),
                      "state": r["state"], "mine": r["user_id"] == user["id"]}
            if admin:
                window["owner"] = models.user_by_id(conn, r["user_id"])["username"]
            windows.append(window)
    windows.sort(key=lambda w: (w["blocked_start_at"], w["setup"]))
    return {"usecase": usecase, "from": models.format_ts(start), "to": models.format_ts(end),
            "slot_min": config.settings.slot_min, "windows": windows}

@app.get("/users")
def users(user: sqlite3.Row = Depends(require_admin),
          conn: sqlite3.Connection = Depends(db_conn)):
    return models.list_users(conn)

@app.patch("/users/{user_id}")
def patch_user(user_id: int, body: UserPatch,
               admin: sqlite3.Row = Depends(require_admin),
               conn: sqlite3.Connection = Depends(db_conn)):
    target = models.user_by_id(conn, user_id)
    if target is None:
        raise DaolabError("not_found", 404, f"unknown user id: {user_id}", {"user_id": user_id})
    if not body.enabled and target["id"] == admin["id"]:
        raise DaolabError("invalid_state", 409, "cannot disable your own account",
                          {"user_id": user_id})
    models.update(conn, "users", user_id, {"enabled": int(body.enabled)})
    models.audit(conn, admin["username"], "admin_override", "user", user_id,
                 {"username": target["username"], "enabled": bool(body.enabled)})
    return user_object(models.user_by_id(conn, user_id))

@app.post("/admin/setups/{name}/force-clean", status_code=202)
def force_clean(name: str, body: ForceClean | None = None,
                admin: sqlite3.Row = Depends(require_admin),
                conn: sqlite3.Connection = Depends(db_conn)):
    """Clear a setup's quarantine (plan/09 §9, B-74), audit-logged. Admin only.

    Default: queue a `reconcile` job for every dirty reservation on the setup (one already
    waiting is reused). The engine destroys the leftovers, verifies, and releases the
    reservations; the setup goes back to `available` once the last one verifies clean
    (B-71), so a queued booking never starts on a testbed that is still dirty. With nothing
    dirty, a quarantined setup is cleared at once.

    `{"skip_verify": true}`: the admin vouches that the testbed is clean (e.g. verify keeps
    flagging something they checked by hand). Every dirty reservation is released and its
    addresses freed now, without running anything. A `maintenance` flag is never touched.
    It is refused on a snapshot-enabled setup, where skipping the home check could hand
    the next user the previous user's `/home/lab`, and when any dirty reservation's residue
    contains `tripwire:`, which would bypass two-admin accept/rebaseline."""
    skip = bool(body and body.skip_verify)
    setup = models.setup_by_name(conn, name)
    if setup is None:
        raise DaolabError("not_found", 404, f"unknown setup: {name}", {"setup": name})
    dirty = models.dirty_reservations(conn, setup["id"])
    if skip:
        tripwire_ids = [r["id"] for r in dirty if _residue_has_tripwire(conn, r)]
        if tripwire_ids:
            models.audit(conn, admin["username"], "force_clean", "setup", setup["id"], {
                "setup": name, "skip_verify": True, "previous_availability": setup["availability"],
                "availability": setup["availability"], "reservations": tripwire_ids,
                "jobs": [], "refused": "tripwire_residue"})
            raise DaolabError("invalid_state", 409,
                              "skip_verify is refused when residue contains tripwire:",
                              {"setup": name, "reason": "tripwire_residue",
                               "reservations": tripwire_ids})
    if skip and setup["snapshot_enabled"]:
        models.audit(conn, admin["username"], "force_clean", "setup", setup["id"], {
            "setup": name, "skip_verify": True, "previous_availability": setup["availability"],
            "availability": setup["availability"], "reservations": [], "jobs": [],
            "refused": "snapshot_enabled"})
        raise DaolabError("invalid_state", 409,
                          "skip_verify is refused on a snapshot-enabled setup",
                          {"setup": name, "reason": "snapshot_enabled", "snapshot_enabled": 1})
    conn.execute("BEGIN IMMEDIATE")
    try:
        previous = setup["availability"]
        job_ids = []
        if skip:
            for r in dirty:
                models.transition_reservation(conn, r["id"], "released", from_state=r["state"])
                ipam.clear(conn, r["id"])
        else:
            for r in dirty:
                waiting = [j for j in models.jobs_for_reservation(conn, r["id"], kind="reconcile")
                           if j["state"] in ("pending", "running")]
                job_ids.append(waiting[-1]["id"] if waiting
                               else models.create_job(conn, r["id"], "reconcile"))
        if previous == "quarantined" and (skip or not dirty):
            models.set_setup_availability(conn, setup["id"], "available")
        availability = conn.execute("SELECT availability FROM setups WHERE id = ?",
                                    (setup["id"],)).fetchone()[0]
        models.audit(conn, admin["username"], "force_clean", "setup", setup["id"], {
            "setup": name, "skip_verify": skip, "previous_availability": previous,
            "availability": availability, "reservations": [r["id"] for r in dirty],
            "jobs": job_ids})
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return {"setup": name, "availability": availability, "previous_availability": previous,
            "skip_verify": skip, "reservations": [r["id"] for r in dirty],
            "jobs": [job_object(models.job_by_id(conn, j)) for j in job_ids]}

@app.get("/admin/audit")
def admin_audit(limit: int = 100, admin: sqlite3.Row = Depends(require_admin),
                conn: sqlite3.Connection = Depends(db_conn)):
    """Append-only log of who did what (B-55). Admin-only; newest first."""
    rows = models.list_audit_events(conn, max(1, min(limit, 1000)))
    return [{"id": r["id"], "actor": r["actor"], "action": r["action"],
             "object_type": r["object_type"], "object_id": r["object_id"],
             "detail": models.from_json(r["detail"]) if r["detail"] else None,
             "trace_id": r["trace_id"], "created_at": r["created_at"]} for r in rows]

def _raise_service(exc) -> None:
    raise DaolabError(exc.code, exc.http_status, exc.message, exc.detail)

def _key_object(row, admin: bool = False) -> dict:
    out = {"id": row["id"], "fingerprint": row["fingerprint"], "state": row["state"],
           "created_at": row["created_at"], "activated_at": row["activated_at"]}
    if admin:
        out["user_id"] = row["user_id"]
    return out

def _approval_object(row) -> dict:
    return {name: row[name] for name in (
        "id", "action", "target_ref", "requested_by", "decided_by", "state", "decided_at",
        "execute_after", "executed_at", "created_at")}

def _decode_nonce(value: str) -> bytes:
    try:
        nonce = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        raise DaolabError("validation_error", 422, "nonce_b64: invalid")
    if len(nonce) != 32:
        raise DaolabError("validation_error", 422, "nonce_b64: invalid")
    return nonce

@app.post("/keys", status_code=201)
def enroll_key(body: KeyEnroll, user: sqlite3.Row = Depends(current_user),
               conn: sqlite3.Connection = Depends(db_conn)):
    try:
        key_id = keys.enroll(conn, user["id"], body.recipient)
    except keys.KeyServiceError as exc:
        _raise_service(exc)
    return {"id": key_id, "fingerprint": keys.fingerprint(body.recipient), "state": "pending"}

@app.get("/keys")
def my_keys(user: sqlite3.Row = Depends(current_user),
            conn: sqlite3.Connection = Depends(db_conn)):
    rows = conn.execute(
        """SELECT id, fingerprint, state, created_at, activated_at FROM keys
           WHERE user_id = ? ORDER BY id""", (user["id"],)).fetchall()
    return [_key_object(row) for row in rows]


@app.get("/keys/rotation")
def my_key_rotation(user: sqlite3.Row = Depends(current_user),
                    conn: sqlite3.Connection = Depends(db_conn)):
    return keys.rotation_status(conn, user["id"])


@app.post("/keys/rotation/confirm")
def confirm_key_rotation(body: RotationConfirm, user: sqlite3.Row = Depends(current_user),
                         conn: sqlite3.Connection = Depends(db_conn)):
    nonce = _decode_nonce(body.nonce_b64)
    if not isinstance(body.fingerprint, str) or not challenges.FINGERPRINT_RE.fullmatch(body.fingerprint):
        raise DaolabError("validation_error", 422, "fingerprint: invalid")
    row = conn.execute(
        "SELECT id FROM keys WHERE user_id = ? AND state = 'pending' AND fingerprint = ?",
        (user["id"], body.fingerprint)).fetchone()
    if row is None:
        raise DaolabError("not_found", 404, "pending key not found")
    conn.execute("BEGIN IMMEDIATE")
    try:
        challenges.consume(conn, body.challenge_id, user, "rotate", body.fingerprint, nonce, models.utcnow())
        models.audit(conn, user["username"], "key_rotate_confirm", "key", row["id"],
                     {"key_id": row["id"], "fingerprint": body.fingerprint})
        conn.execute("COMMIT")
    except challenges.ChallengeError as exc:
        conn.execute("ROLLBACK")
        _raise_service(exc)
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return {"ok": True, "fingerprint": body.fingerprint}

@app.get("/admin/keys")
def admin_keys(state: Literal["pending", "active", "retired", "revoked"] | None = None,
               admin: sqlite3.Row = Depends(require_admin),
               conn: sqlite3.Connection = Depends(db_conn)):
    sql = """SELECT k.*, u.username FROM keys k JOIN users u ON u.id = k.user_id"""
    params = ()
    if state is not None:
        sql += " WHERE k.state = ?"
        params = (state,)
    rows = conn.execute(sql + " ORDER BY k.id", params).fetchall()
    return [{**_key_object(row, admin=True), "username": row["username"]} for row in rows]

@app.post("/admin/keys/{key_id}/activate")
def activate_key(key_id: int, admin: sqlite3.Row = Depends(require_admin),
                 conn: sqlite3.Connection = Depends(db_conn)):
    try:
        keys.activate(conn, key_id, admin)
    except keys.KeyServiceError as exc:
        _raise_service(exc)
    row = conn.execute("SELECT * FROM keys WHERE id = ?", (key_id,)).fetchone()
    return {**_key_object(row, admin=True), "activated_by": row["activated_by"]}

@app.post("/admin/approvals", status_code=201)
def request_approval(body: ApprovalCreate, admin: sqlite3.Row = Depends(require_admin),
                     conn: sqlite3.Connection = Depends(db_conn)):
    try:
        approval_id = approvals.request(conn, body.action, body.target_ref, admin)
    except approvals.ApprovalServiceError as exc:
        _raise_service(exc)
    return {"id": approval_id, "action": body.action, "target_ref": body.target_ref,
            "state": "pending", "requested_by": admin["id"]}

@app.get("/admin/approvals")
def admin_approvals(state: Literal["pending", "approved", "rejected", "cancelled"] | None = None,
                    admin: sqlite3.Row = Depends(require_admin),
                    conn: sqlite3.Connection = Depends(db_conn)):
    sql = "SELECT * FROM admin_approvals"
    params = ()
    if state is not None:
        sql += " WHERE state = ?"
        params = (state,)
    rows = conn.execute(sql + " ORDER BY id", params).fetchall()
    return [_approval_object(row) for row in rows]

def _decide_approval(approval_id: int, admin: sqlite3.Row, conn: sqlite3.Connection,
                     approve: bool) -> dict:
    try:
        approvals.decide(conn, approval_id, admin, approve, models.utcnow())
    except approvals.ApprovalServiceError as exc:
        _raise_service(exc)
    return _approval_object(conn.execute("SELECT * FROM admin_approvals WHERE id = ?",
                                         (approval_id,)).fetchone())

@app.post("/admin/approvals/{approval_id}/approve")
def approve_approval(approval_id: int, admin: sqlite3.Row = Depends(require_admin),
                     conn: sqlite3.Connection = Depends(db_conn)):
    return _decide_approval(approval_id, admin, conn, True)

@app.post("/admin/approvals/{approval_id}/reject")
def reject_approval(approval_id: int, admin: sqlite3.Row = Depends(require_admin),
                    conn: sqlite3.Connection = Depends(db_conn)):
    return _decide_approval(approval_id, admin, conn, False)

@app.get("/approvals")
def my_approvals(user: sqlite3.Row = Depends(current_user),
                 conn: sqlite3.Connection = Depends(db_conn)):
    rows = conn.execute(
        "SELECT id, target_ref FROM admin_approvals WHERE action = 'lost_key_reset' ORDER BY id").fetchall()
    key_ids = []
    for row in rows:
        ref = row["target_ref"]
        suffix = ref[4:] if ref.startswith("key:") else ""
        if suffix.isdigit():
            key_ids.append((row["id"], int(suffix)))
    mine = {row["id"] for row in conn.execute(
        "SELECT id FROM keys WHERE user_id = ?", (user["id"],)).fetchall()}
    visible = [aid for aid, key_id in key_ids if key_id in mine]
    if not visible:
        return []
    marks = ",".join("?" for _ in visible)
    return [_approval_object(row) for row in conn.execute(
        f"SELECT * FROM admin_approvals WHERE id IN ({marks}) ORDER BY id", visible).fetchall()]

@app.post("/challenges")
def create_challenge(body: ChallengeCreate, user: sqlite3.Row = Depends(current_user),
                     conn: sqlite3.Connection = Depends(db_conn)):
    try:
        result = challenges.issue(conn, user, body.purpose, body.target_ref, models.utcnow())
    except challenges.ChallengeError as exc:
        _raise_service(exc)
    return {"challenge_id": result["challenge_id"], "expires_at": result["expires_at"],
            "ciphertext": result["ciphertext"].decode("ascii")}

@app.post("/approvals/{approval_id}/cancel")
def cancel_approval(approval_id: int, body: ChallengeAnswer,
                    user: sqlite3.Row = Depends(current_user),
                    conn: sqlite3.Connection = Depends(db_conn)):
    nonce = _decode_nonce(body.nonce_b64)
    try:
        approvals.cancel_by_owner(conn, approval_id, user, models.utcnow(), nonce,
                                  body.challenge_id)
    except (approvals.ApprovalServiceError, challenges.ChallengeError) as exc:
        _raise_service(exc)
    row = conn.execute("SELECT * FROM admin_approvals WHERE id = ?", (approval_id,)).fetchone()
    return _approval_object(row)

def _parse_start(value: str | None, now: datetime) -> datetime:
    if value is None or value == "now":
        return now
    try:
        return models.parse_ts(value)
    except ValueError:
        raise DaolabError("validation_error", 422, f"start_at: invalid timestamp: {value}")

@app.post("/reservations", status_code=201)
def create_reservation(body: ReservationCreate,
                       user: sqlite3.Row = Depends(current_user),
                       conn: sqlite3.Connection = Depends(db_conn)):
    now = datetime.now(timezone.utc)
    hours = body.hours if body.hours is not None else config.settings.default_hours
    if hours < 1:
        raise DaolabError("validation_error", 422, "hours: must be >= 1")
    start = _parse_start(body.start_at, now)
    is_diy = body.usecase == "diy"
    if is_diy and (body.setup is None or body.templates is None):
        raise DaolabError("validation_error", 422,
                          "setup and templates are required when usecase is diy")
    if not is_diy and (body.setup is not None or body.templates is not None):
        raise DaolabError("validation_error", 422,
                          "setup and templates are only valid when usecase is diy")

    uc = models.usecase_by_name(conn, body.usecase)
    if uc is None:
        raise DaolabError("not_found", 404, f"unknown use case: {body.usecase}",
                          {"usecase": body.usecase})
    if uc["yaml_path"] is None:
        raise DaolabError("usecase_unavailable", 409, f"{body.usecase} is planned (no YAML yet)",
                          {"reason": "no_yaml"})
    if not _deployable(uc):
        raise DaolabError("usecase_unavailable", 409,
                          f"{body.usecase} is not enabled on this lab yet",
                          {"reason": "not_enabled", "deployable": list(config.settings.deployable)})
    if is_diy:
        assert body.setup is not None and body.templates is not None   # enforced by the check above
        setup = models.setup_by_name(conn, body.setup)
        if setup is None:
            raise DaolabError("not_found", 404, f"unknown setup: {body.setup}",
                              {"setup": body.setup})
        hosts = models.setup_vm_hosts(conn, setup["id"])
        if not all(models.template_name_ok(t) for t in body.templates.values()):
            # the value is user text that ansible would template: plain names only
            raise DaolabError("validation_error", 422,
                              "templates: a template name may use letters, digits, space and "
                              "._()+:@- only (1-128 characters)")
        if set(body.templates.keys()) != hosts:
            missing = sorted(hosts - set(body.templates.keys()))
            extra = sorted(set(body.templates.keys()) - hosts)
            parts = []
            if missing:
                parts.append(f"templates missing hosts: {', '.join(missing)}")
            if extra:
                parts.append(f"unknown hosts: {', '.join(extra)}")
            raise DaolabError("validation_error", 422, "; ".join(parts))

    ssh_pubkey, access_password = _deploy_access(body.ssh_pubkey)
    conn.execute("BEGIN IMMEDIATE")
    try:
        if user["role"] != "admin":
            for reason, states, limit in (
                    ("live", models.LIVE_RESERVATION_STATES,
                     config.settings.max_live_reservations),
                    ("future", models.FUTURE_RESERVATION_STATES,
                     config.settings.max_future_reservations)):
                current = models.count_user_reservations(conn, user["id"], states)
                if current >= limit:
                    raise DaolabError(
                        "quota_exceeded", 409,
                        f"at most {limit} {reason} reservation(s) per user; "
                        f"you already have {current}",
                        {"reason": reason, "limit": limit, "current": current})
        placement = scheduler.place(
            conn,
            scheduler.PlacementRequest(usecase=body.usecase, requested_start_at=start,
                                       hours=hours, setup=body.setup, mode=body.mode),
            now, _sched_config())
        if isinstance(placement, scheduler.NoSetup):
            raise DaolabError(
                "unmet_capability", 409,
                f"no setup satisfies requires for {body.usecase}; "
                f"missing: {', '.join(placement.missing)}",
                {"usecase": body.usecase, "missing": placement.missing,
                 "closest_setup": placement.closest_setup})
        if isinstance(placement, scheduler.NoFreeSlot):
            raise DaolabError("usecase_unavailable", 409,
                              f"no free slot for {body.usecase} within "
                              f"{placement.horizon_hours}h",
                              {"reason": "no_free_slot",
                               "horizon_hours": placement.horizon_hours})
        if isinstance(placement, scheduler.NoFit):
            raise DaolabError(
                "slot_conflict", 409,
                f"{body.usecase}: requested window "
                f"{models.format_ts(placement.start_at)}.."
                f"{models.format_ts(placement.end_at)} is not available "
                f"({placement.reason})",
                {"usecase": body.usecase,
                 "start_at": models.format_ts(placement.start_at),
                 "end_at": models.format_ts(placement.end_at),
                 "reason": placement.reason,
                 "alternatives": [models.format_ts(a) for a in placement.alternatives]})
        setup_row = conn.execute("SELECT snapshot_enabled, name FROM setups WHERE id = ?",
                                  (placement.setup_id,)).fetchone()
        save_snapshot = 0
        if setup_row and setup_row["snapshot_enabled"] == 1:
            if keys.active_key(conn, user["id"]) is None:
                raise DaolabError("snapshot_key_required", 409,
                                  "active snapshot key required for snapshot-enabled setup",
                                  {"setup": setup_row["name"]})
            if keys.reset_open_for_user(conn, user["id"]):
                raise DaolabError("snapshot_reset_pending", 409,
                                  "snapshot key reset is pending",
                                  {"setup": setup_row["name"]})
            n = conn.execute(
                "SELECT COUNT(*) FROM snapshots WHERE user_id=? AND state IN ('saved','capturing')",
                (user["id"],)).fetchone()[0]
            if n >= config.settings.snapshot_quota_per_user:
                raise DaolabError("snapshot_quota", 409, "snapshot quota exceeded",
                                  {"limit": config.settings.snapshot_quota_per_user, "current": n})
            # Byte quota is intentionally not enforced in B-108a: snapshots schema has no
            # size column; capture-time free-space guard remains (B-109c). Follow-up with DDL sign-off.
            save_snapshot = 1
        rid = models.insert(conn, "reservations", {
            "user_id": user["id"], "usecase_id": uc["id"], "setup_id": placement.setup_id,
            "state": "queued", "requested_start_at": models.format_ts(start),
            "start_at": models.format_ts(placement.start_at),
            "end_at": models.format_ts(placement.end_at),
            "diy": int(is_diy),
            "diy_templates": models.to_json(body.templates) if is_diy else None,
            "ssh_pubkey": ssh_pubkey, "access_password": access_password,
            "mode": body.mode, "save_snapshot": int(save_snapshot),
        })
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return reservation_object(conn, models.reservation_by_id(conn, rid))

@app.get("/reservations")
def list_reservations(all: int = 0,
                      user: sqlite3.Row = Depends(current_user),
                      conn: sqlite3.Connection = Depends(db_conn)):
    if all:
        if user["role"] != "admin":
            raise DaolabError("forbidden", 403, "admin role required for GET /reservations?all=1",
                              {"required_role": "admin"})
        rows = models.list_reservations(conn)
    else:
        rows = models.list_reservations(conn, user["id"])
    return [reservation_object(conn, r) for r in rows]

def _owned_reservation(conn, res_id: int, user) -> sqlite3.Row:
    row = models.reservation_by_id(conn, res_id)
    if row is None:
        raise DaolabError("not_found", 404, f"unknown reservation: {res_id}", {"id": res_id})
    if row["user_id"] != user["id"] and user["role"] != "admin":
        raise DaolabError("forbidden", 403, "not your reservation", {"id": res_id})
    return row

@app.get("/reservations/{res_id}")
def get_reservation(res_id: int, user: sqlite3.Row = Depends(current_user),
                    conn: sqlite3.Connection = Depends(db_conn)):
    return reservation_object(conn, _owned_reservation(conn, res_id, user))

@app.delete("/reservations/{res_id}")
def cancel_reservation(res_id: int, user: sqlite3.Row = Depends(current_user),
                       conn: sqlite3.Connection = Depends(db_conn)):
    """Cancel a `queued` booking (plan/09 §4/§10): `queued -> released`, nothing ran so there
    is nothing to clean. A live slot is *not* cancelled here: end it early with
    `POST /reservations/{id}/cleanup`, which runs teardown + verify. Any other state is
    `409 invalid_state`."""
    row = _owned_reservation(conn, res_id, user)
    if row["state"] != "queued":
        raise DaolabError("invalid_state", 409,
                          f"cannot cancel a reservation in state {row['state']}",
                          {"state": row["state"]})
    conn.execute("BEGIN IMMEDIATE")
    try:
        try:
            models.transition_reservation(conn, res_id, "released", from_state="queued")
        except models.ReservationStateError:   # the engine moved it between our read and write
            current = models.reservation_by_id(conn, res_id)["state"]
            raise DaolabError("invalid_state", 409,
                              f"cannot cancel a reservation in state {current}",
                              {"state": current})
        models.audit(conn, user["username"], "cancel", "reservation", res_id,
                     {"previous_state": "queued", "state": "released"})
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return {"id": res_id, "state": "released"}

@app.post("/reservations/{res_id}/cleanup", status_code=202)
def cleanup_reservation(res_id: int, user: sqlite3.Row = Depends(current_user),
                        conn: sqlite3.Connection = Depends(db_conn)):
    """Owner ends a running slot early (plan/09 §4): `ready`/`active` -> `cleaning` plus a
    pending `cleanup` job the engine will run, `202`. Any other state -> `409 invalid_state`."""
    row = _owned_reservation(conn, res_id, user)
    if row["state"] not in ("ready", "active"):
        raise DaolabError("invalid_state", 409,
                          f"cannot clean up a reservation in state {row['state']}",
                          {"state": row["state"]})
    conn.execute("BEGIN IMMEDIATE")
    try:
        try:
            models.transition_reservation(conn, res_id, "cleaning", from_state=row["state"])
        except models.ReservationStateError:   # the engine moved it under us
            current = models.reservation_by_id(conn, res_id)["state"]
            raise DaolabError("invalid_state", 409,
                              f"cannot clean up a reservation in state {current}",
                              {"state": current})
        job_id = models.create_job(conn, res_id, "cleanup")
        models.audit(conn, user["username"], "cleanup", "reservation", res_id,
                     {"previous_state": row["state"], "state": "cleaning"})
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return {"id": res_id, "state": "cleaning",
            "job": job_object(models.job_by_id(conn, job_id))}

@app.post("/reservations/{res_id}/redeploy", status_code=202)
def redeploy_reservation(res_id: int, user: sqlite3.Row = Depends(current_user),
                         conn: sqlite3.Connection = Depends(db_conn)):
    """Owner re-runs `deploy.yml` for a live reservation (plan/09 §4) — idempotent replay,
    allowed only inside its slot. Returns `202` + the new `deploy` job (attempt + 1); a
    request outside `[start_at, end_at)` or in any non-live state is `409 invalid_state`."""
    row = _owned_reservation(conn, res_id, user)
    now = datetime.now(timezone.utc)
    if not (models.parse_ts(row["start_at"]) <= now < models.parse_ts(row["end_at"])):
        raise DaolabError("invalid_state", 409, f"reservation {res_id} is outside its slot",
                          {"state": row["state"], "start_at": row["start_at"],
                           "end_at": row["end_at"]})
    if row["state"] not in ("ready", "active"):
        raise DaolabError("invalid_state", 409,
                          f"cannot redeploy a reservation in state {row['state']}",
                          {"state": row["state"]})
    conn.execute("BEGIN IMMEDIATE")
    try:
        prev = models.jobs_for_reservation(conn, res_id, kind="deploy")
        attempt = max((j["attempt"] for j in prev), default=0) + 1
        job_id = models.create_job(conn, res_id, "deploy", attempt=attempt)
        models.audit(conn, user["username"], "redeploy", "reservation", res_id,
                     {"attempt": attempt})
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return {"id": res_id, "state": row["state"],
            "job": job_object(models.job_by_id(conn, job_id))}

# ---- health (B-66, plan/09 §8) ----------------------------------------------

_HEALTH_CACHE_SEC = 15.0
_health_cache: dict[int, tuple[float, dict]] = {}      # reservation id -> (monotonic, verdict)
_LIVE_STATES = ("ready", "active")

def _latest_job(conn, res_id: int, kind: str):
    jobs = models.jobs_for_reservation(conn, res_id, kind=kind)
    return jobs[-1] if jobs else None

def _probe_summary(job) -> dict | None:
    if job is None:
        return None
    return {"job_id": job["id"], "state": job["state"], "error": job["error"],
            "steps": models.job_steps(job), "finished_at": job["finished_at"]}

def _evaluate_cached(conn, res_id: int) -> tuple[dict, bool]:
    """The verdict for a live reservation, at most _HEALTH_CACHE_SEC old. Returns (verdict,
    served_from_cache). A dashboard polling every 30 s per card costs one evaluation per 15 s
    per reservation, however many tabs are open."""
    hit = _health_cache.get(res_id)
    now = time.monotonic()
    if hit is not None and now - hit[0] < _HEALTH_CACHE_SEC:
        return hit[1], True
    verdict = health_eval.verdict_object(
        health_eval.evaluate_reservation(conn, res_id, datetime.now(timezone.utc)))
    _health_cache[res_id] = (now, verdict)
    return verdict, False

@app.get("/reservations/{res_id}/health")
def reservation_health(res_id: int, user: sqlite3.Row = Depends(current_user),
                       conn: sqlite3.Connection = Depends(db_conn)):
    """The latest health verdict with every check (owner). Evaluated from Prometheus with a
    15 s cache when the telemetry stack is on; otherwise `unknown`, and health is whatever
    the last probe job (POST .../health/probe) found. Always carries the deploy trace id."""
    row = _owned_reservation(conn, res_id, user)
    deploy = _latest_job(conn, res_id, "deploy")
    probe = _probe_summary(_latest_job(conn, res_id, "health_probe"))
    base = {"reservation_id": res_id, "state": row["state"],
            "trace_id": deploy["trace_id"] if deploy else None, "probe": probe,
            "cached": False}
    if row["state"] not in _LIVE_STATES:
        return {**base, "verdict": "unknown", "checks": [], "evaluated_at": None,
                "last_seen": None, "reason": f"reservation is {row['state']}"}
    if not (config.settings.otel_endpoint or "").strip():
        return {**base, "verdict": "unknown", "checks": [], "evaluated_at": None,
                "last_seen": None,
                "reason": "telemetry stack is off (DAOLAB_OTEL_ENDPOINT unset); "
                          "see the probe result"}
    verdict, cached = _evaluate_cached(conn, res_id)
    return {**base, **verdict, "cached": cached}

@app.post("/reservations/{res_id}/health/probe", status_code=202)
def probe_reservation(res_id: int, user: sqlite3.Row = Depends(current_user),
                      conn: sqlite3.Connection = Depends(db_conn)):
    """On-demand active check (owner): queues a `health_probe` job, which runs the use case's
    verify command; the result is recorded on the job. A probe already waiting or running is
    returned instead of queueing another. 409 unless the reservation is ready or active."""
    row = _owned_reservation(conn, res_id, user)
    if row["state"] not in _LIVE_STATES:
        raise DaolabError("invalid_state", 409,
                          f"cannot probe a reservation in state {row['state']}",
                          {"state": row["state"]})
    conn.execute("BEGIN IMMEDIATE")
    try:
        waiting = [j for j in models.jobs_for_reservation(conn, res_id, kind="health_probe")
                   if j["state"] in ("pending", "running")]
        job_id = waiting[-1]["id"] if waiting else models.create_job(conn, res_id, "health_probe")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return {"id": res_id, "state": row["state"], "job": job_object(models.job_by_id(conn, job_id))}

@app.get("/jobs/{job_id}")
def get_job(job_id: int, user: sqlite3.Row = Depends(current_user),
            conn: sqlite3.Connection = Depends(db_conn)):
    """A job's state, steps, `trace_id` and log tail (plan/09 §4); owner-gated."""
    job = models.job_by_id(conn, job_id)
    if job is None:
        raise DaolabError("not_found", 404, f"unknown job: {job_id}", {"id": job_id})
    _owned_reservation(conn, job["reservation_id"], user)
    return job_object(job)

@app.get("/reservations/{res_id}/jobs")
def reservation_jobs(res_id: int, user: sqlite3.Row = Depends(current_user),
                     conn: sqlite3.Connection = Depends(db_conn)):
    """Every job of a reservation, oldest first, in the GET /jobs/{id} shape (owner or admin):
    what the admin dashboard's reservation detail shows - steps, errors, traces, log tails."""
    _owned_reservation(conn, res_id, user)
    return [job_object(j) for j in models.jobs_for_reservation(conn, res_id)]

@app.get("/reservations/{res_id}/events")
def reservation_events(res_id: int, request: Request, user: sqlite3.Row = Depends(current_user),
                       conn: sqlite3.Connection = Depends(db_conn)):
    """SSE of a reservation's state changes and job steps (owner only); the dashboard
    progress bar uses this and falls back to polling (plan/09 §4). The ownership check uses
    the request's connection; the stream opens its own per poll (AUD-16)."""
    _owned_reservation(conn, res_id, user)
    return StreamingResponse(_reservation_events(res_id, request),
                             media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

@app.post("/internal/vm-ip")
def vm_ip_callback(body: VmIpCallback, _: None = Depends(require_internal),
                   conn: sqlite3.Connection = Depends(db_conn)):
    """The playbook reports the address a role came up on (B-97, mistakes.md J10/P5). Only
    while the reservation is deploying or live, and only the address daolab gave that role:
    a VM role's own `leased` address, the DPU role the setup's static DPU address. Anything
    else is refused, so a wrong post cannot redirect the user's SSH line or the proxy."""
    try:
        ip = str(ipaddress.ip_address(body.ip))
    except ValueError:
        raise DaolabError("validation_error", 422, f"ip: not an IP address: {body.ip}")
    res = models.reservation_by_id(conn, body.reservation_id)
    if res is None:
        raise DaolabError("not_found", 404,
                          f"unknown reservation {body.reservation_id}",
                          {"reservation_id": body.reservation_id})
    vm = models.vm_by_role(conn, body.reservation_id, body.role)
    if vm is None:
        raise DaolabError("not_found", 404,
                          f"no vm for reservation {body.reservation_id} role {body.role}",
                          {"reservation_id": body.reservation_id, "role": body.role})
    if res["state"] not in _LEASE_STATES:
        raise DaolabError("invalid_state", 409,
                          f"reservation {body.reservation_id} is {res['state']}; addresses are "
                          f"recorded only while {', '.join(_LEASE_STATES)}",
                          {"reservation_id": body.reservation_id, "state": res["state"]})
    if vm["name"] is None:                       # the DPU role: its static inventory address
        expected = _dpu_address(conn, res["setup_id"])
    else:
        lease = models.ip_lease_by_role(conn, body.reservation_id, body.role)
        if lease is None:
            raise DaolabError("no_lease", 409,
                              f"role {body.role} of reservation {body.reservation_id} has no "
                              f"leased address", {"reservation_id": body.reservation_id,
                                                  "role": body.role})
        expected = lease["ip"]
    if ip != expected:
        raise DaolabError("ip_mismatch", 403,
                          f"{ip} is not the address daolab gave role {body.role}",
                          {"reservation_id": body.reservation_id, "role": body.role,
                           "expected": expected, "posted": ip})
    models.set_vm_ip(conn, vm["id"], ip)         # idempotent: re-posting is a harmless UPDATE
    return {"ok": True}

# ---- IP leases for the deploy playbook (B-42, plan/09 §6) ------------------

_LEASE_STATES = ("provisioning", "ready", "active")     # deploying, or a redeploy in the slot

def _lease_target(conn, reservation_id: int, role: str):
    """The reservation + VM a playbook may lease for; raises the API error otherwise."""
    res = models.reservation_by_id(conn, reservation_id)
    if res is None:
        raise DaolabError("not_found", 404, f"unknown reservation: {reservation_id}",
                          {"reservation_id": reservation_id})
    if res["state"] not in _LEASE_STATES:
        raise DaolabError("invalid_state", 409,
                          f"reservation {reservation_id} is {res['state']}; addresses are "
                          f"leased only while {', '.join(_LEASE_STATES)}",
                          {"reservation_id": reservation_id, "state": res["state"]})
    vm = models.vm_by_role(conn, reservation_id, role)
    if vm is None:
        raise DaolabError("not_found", 404,
                          f"no vm for reservation {reservation_id} role {role}",
                          {"reservation_id": reservation_id, "role": role})
    if vm["name"] is None:
        raise DaolabError("validation_error", 422,
                          f"role {role} runs on the DPU and has no VM to lease an address for",
                          {"reservation_id": reservation_id, "role": role})
    return res

def _lease(conn, reservation_id: int, role: str):
    try:
        return ipam.lease(conn, reservation_id, role)
    except ipam.PoolExhausted as e:
        raise DaolabError("pool_exhausted", 409, str(e), {"reservation_id": reservation_id})
    except ipam.IpamError as e:
        raise DaolabError("no_ip_pool", 409, str(e), {})

@app.post("/internal/leases")
def lease_ip(body: LeaseRequest, _: None = Depends(require_internal),
             conn: sqlite3.Connection = Depends(db_conn)):
    """The deploy playbook asks for a VM's address (plan/09 §6). Idempotent per
    (reservation, role): a replayed playbook gets the same address back. Only while the
    reservation is deploying or live; only for VM roles (the DPU has its own address)."""
    conn.execute("BEGIN IMMEDIATE")              # state check and lease see the same row
    try:
        _lease_target(conn, body.reservation_id, body.role)
        lease = _lease(conn, body.reservation_id, body.role)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return ipam.lease_object(lease)

@app.post("/internal/leases/conflict")
def lease_conflict(body: LeaseConflict, _: None = Depends(require_internal),
                   conn: sqlite3.Connection = Depends(db_conn)):
    """Something outside daolab answers on a leased address (the playbook arpings it from the
    VM's dom0 before use). The address is quarantined so it is never issued again, and the same
    (reservation, role) gets a new one, returned here."""
    try:
        ip = str(ipaddress.ip_address(body.ip))
    except ValueError:
        raise DaolabError("validation_error", 422, f"ip: not an IP address: {body.ip}")
    conn.execute("BEGIN IMMEDIATE")
    try:
        try:
            bad = ipam.mark_conflict(conn, ip)
        except ipam.IpamError as e:
            raise DaolabError("not_found", 404, str(e), {"ip": ip})
        _lease_target(conn, bad["reservation_id"], bad["role"])
        lease = _lease(conn, bad["reservation_id"], bad["role"])
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    log.warning("ip %s answers outside daolab: quarantined; reservation %s role %s now has %s",
                ip, bad["reservation_id"], bad["role"], lease["ip"])
    return {**ipam.lease_object(lease), "replaced": ip}

# ---- DPU access: sshd AuthorizedKeysCommand (B-51, plan/09 §7) -------------

def _authz_secret_ok(given: str | None) -> bool:
    """The DPU's `daolab-keys` holds DAOLAB_AUTHZ_SECRET, a read-only secret that cannot lease
    addresses or post VM IPs. DAOLAB_INTERNAL_SECRET is accepted too (it is the superset)."""
    if not given:
        return False
    for secret in (config.settings.authz_secret, config.settings.internal_secret):
        if secret and hmac.compare_digest(given, secret):
            return True
    return False

@app.get("/internal/authz/keys", response_class=PlainTextResponse)
def authz_keys(host: str = "", login: str = "",
               x_daolab_secret: str | None = Header(None)):
    """The authorized_keys lines valid for `login`@`host` right now, as plain text sshd reads
    directly (one key per line). Empty means no access, and so does every error: the caller
    is sshd, so failing closed is the only safe answer."""
    if not _authz_secret_ok(x_daolab_secret):
        return PlainTextResponse("", status_code=401)
    conn = None
    try:
        conn = models.connect(config.settings.db_path)
        keys = access.keys_for(conn, host, login, datetime.now(timezone.utc))
    except Exception:                                     # noqa: BLE001 — fail closed
        log.exception("authz keys for %s@%s failed; answering no keys", login, host)
        return PlainTextResponse("")
    finally:
        if conn is not None:
            conn.close()
    return PlainTextResponse("".join(f"{k}\n" for k in keys))

# ---- static dashboards (registered after all API routes) -------------------

PAGE_CSP = ("default-src 'self'; script-src 'self' https://cdn.jsdelivr.net; "
            "object-src 'none'; base-uri 'none'")

def _snapshot_object(conn, row) -> dict:
    setup = conn.execute("SELECT name FROM setups WHERE id = ?", (row["setup_id"],)).fetchone()
    held_by = None
    if row["delete_after"] is not None:
        if row["hold_approval_id"] is not None:
            held_by = f"approval:{row['hold_approval_id']}"
        else:
            by = conn.execute("SELECT role FROM users WHERE id = ?", (row["delete_requested_by"],)).fetchone()
            held_by = "admin" if by and by["role"] == "admin" else "own"
    return {"public_id": row["public_id"], "setup": setup["name"] if setup else None,
            "state": row["state"], "created_at": row["created_at"],
            "delete_after": row["delete_after"], "held_by": held_by}

# ---- snapshots (B-108a) -----------------------------------------------------

def _snapshot_row(conn, public_id: str):
    row = conn.execute("SELECT * FROM snapshots WHERE public_id = ?", (public_id,)).fetchone()
    if row is None:
        raise DaolabError("not_found", 404, f"unknown snapshot: {public_id}", {"public_id": public_id})
    return row

def _snapshot_owner(row, user):
    if row["user_id"] != user["id"] and user["role"] != "admin":
        raise DaolabError("not_found", 404, f"unknown snapshot: {row['public_id']}",
                          {"public_id": row["public_id"]})

@app.get("/snapshots")
def list_snapshots(user: sqlite3.Row = Depends(current_user),
                   conn: sqlite3.Connection = Depends(db_conn)):
    rows = conn.execute("SELECT * FROM snapshots WHERE user_id = ? ORDER BY id DESC",
                        (user["id"],)).fetchall()
    return [_snapshot_object(conn, r) for r in rows]

def _snapshot_file(public_id: str, kind: str, user, conn):
    row = _snapshot_row(conn, public_id); _snapshot_owner(row, user)
    if row["state"] != "saved":
        raise DaolabError("not_found", 404, f"snapshot not saved: {public_id}", {"public_id": public_id})
    path = snapshots.paths(config.settings.snapshot_root, row["user_id"], public_id)[kind]
    if not os.path.exists(path):
        raise DaolabError("not_found", 404, "snapshot file missing", {"public_id": public_id})
    names = {"key": f"{public_id}.key.age", "hdr": f"{public_id}.hdr.json", "age": f"{public_id}.age"}
    return FileResponse(path, filename=names[kind])

@app.get("/snapshots/{public_id}/key.age")
def snapshot_key(public_id: str, user: sqlite3.Row = Depends(current_user),
                 conn: sqlite3.Connection = Depends(db_conn)):
    return _snapshot_file(public_id, "key", user, conn)


@app.put("/snapshots/{public_id}/key.age")
def snapshot_key_rewrap(public_id: str, body: SnapshotKeyAgeUpload,
                        user: sqlite3.Row = Depends(current_user),
                        conn: sqlite3.Connection = Depends(db_conn)):
    """B-106b: replace key.age with the client's rewrap to the user's new active key. The client
    is trusted for its own data (the API can't open key.age), so only the shape is checked. The
    row checks, the file write and the row update run in one write transaction; a crash between
    os.replace and COMMIT leaves a file the new identity opens and a row on the old key, which
    `daolab key rotate --complete` repairs by uploading the same bytes again."""
    try:
        data = base64.b64decode(body.key_age_b64, validate=True)
    except (binascii.Error, ValueError):
        raise DaolabError("validation_error", 422, "key_age_b64: invalid")
    if not data or len(data) > 65536:
        raise DaolabError("validation_error", 422, "key_age_b64: invalid")
    if not data.startswith(AGE_FILE_HEADER):
        raise DaolabError("validation_error", 422, "key_age_b64: not an age file")
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT * FROM snapshots WHERE public_id = ? AND user_id = ?", (public_id, user["id"])).fetchone()
        if row is None:
            raise DaolabError("not_found", 404, "snapshot not found")
        if row["state"] == "capturing":
            raise DaolabError("snapshot_capturing", 409, "snapshot is still capturing; retry later")
        if row["state"] != "saved":
            raise DaolabError("invalid_state", 409, "snapshot is not rewritable")
        key = conn.execute("SELECT * FROM keys WHERE id = ? AND user_id = ?", (body.key_id, user["id"])).fetchone()
        if key is None or key["state"] != "active":
            raise DaolabError("validation_error", 422, "key_id: active key required")
        old_key = conn.execute("SELECT state FROM keys WHERE id = ?", (row["key_id"],)).fetchone()
        if old_key is None or old_key["state"] != "retired":
            raise DaolabError("invalid_state", 409, "snapshot is not awaiting rotation")
        path = snapshots.paths(config.settings.snapshot_root, user["id"], public_id)["key"]
        try:                                  # AUD-17: root and u<uid> as real dirs, mode 0700
            snapshots.ensure_dirs(config.settings.snapshot_root, user["id"])
        except snapshots.SnapshotError:
            raise DaolabError("storage_unsafe", 500, "snapshot storage is not safe to write")
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=os.path.dirname(path))
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        cur = conn.execute(
            """UPDATE snapshots SET key_id = ?, updated_at = ?
               WHERE id = ? AND key_id = ? AND state = 'saved'""",
            (body.key_id, models.utcnow(), row["id"], row["key_id"]))
        if cur.rowcount != 1:
            raise DaolabError("conflict", 409, "snapshot changed during the upload; retry")
        models.audit(conn, user["username"], "snapshot_rewrap", "snapshot", row["id"],
                     {"public_id": public_id, "old_key_id": row["key_id"], "new_key_id": body.key_id})
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return {"ok": True, "public_id": public_id, "key_id": body.key_id}

@app.get("/snapshots/{public_id}/hdr.json")
def snapshot_hdr(public_id: str, user: sqlite3.Row = Depends(current_user),
                 conn: sqlite3.Connection = Depends(db_conn)):
    return _snapshot_file(public_id, "hdr", user, conn)

@app.get("/snapshots/{public_id}/payload")
def snapshot_payload(public_id: str, user: sqlite3.Row = Depends(current_user),
                     conn: sqlite3.Connection = Depends(db_conn)):
    return _snapshot_file(public_id, "age", user, conn)

@app.post("/snapshots/{public_id}/delete")
def snapshot_delete_hold(public_id: str, body: ChallengeAnswer,
                         user: sqlite3.Row = Depends(current_user),
                         conn: sqlite3.Connection = Depends(db_conn)):
    row = _snapshot_row(conn, public_id); _snapshot_owner(row, user)
    nonce = _decode_nonce(body.nonce_b64)
    now = models.utcnow()
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = _snapshot_row(conn, public_id)
        challenges.consume(conn, body.challenge_id, user, "delete", public_id, nonce, now)
        snapshot_holds.place_own_hold(conn, row, user["id"], now)
        models.audit(conn, user["username"], "snapshot_hold", "snapshot", row["id"],
                     {"public_id": public_id})
        conn.execute("COMMIT")
    except challenges.ChallengeError as exc:
        conn.execute("ROLLBACK"); _raise_service(exc)
    except snapshot_holds.SnapshotHoldError as exc:
        conn.execute("ROLLBACK")
        raise DaolabError("invalid_state", 409, str(exc), {"public_id": public_id})
    except Exception:
        conn.execute("ROLLBACK"); raise
    return _snapshot_object(conn, conn.execute(
        "SELECT * FROM snapshots WHERE public_id=?", (public_id,)).fetchone())

@app.post("/snapshots/{public_id}/cancel-delete")
def snapshot_cancel_delete(public_id: str, body: ChallengeAnswer,
                           user: sqlite3.Row = Depends(current_user),
                           conn: sqlite3.Connection = Depends(db_conn)):
    row = _snapshot_row(conn, public_id); _snapshot_owner(row, user)
    nonce = _decode_nonce(body.nonce_b64)
    now = models.utcnow()
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = _snapshot_row(conn, public_id)
        challenges.consume(conn, body.challenge_id, user, "cancel_delete", public_id, nonce, now)
        snapshot_holds.clear_own_hold(conn, row, now)
        models.audit(conn, user["username"], "snapshot_hold_cancel", "snapshot", row["id"],
                     {"public_id": public_id})
        conn.execute("COMMIT")
    except challenges.ChallengeError as exc:
        conn.execute("ROLLBACK"); _raise_service(exc)
    except snapshot_holds.SnapshotHoldError as exc:
        conn.execute("ROLLBACK")
        raise DaolabError("invalid_state", 409, str(exc), {"public_id": public_id})
    except Exception:
        conn.execute("ROLLBACK"); raise
    return _snapshot_object(conn, conn.execute(
        "SELECT * FROM snapshots WHERE public_id=?", (public_id,)).fetchone())

@app.post("/admin/snapshots/{public_id}/delete")
def admin_snapshot_delete(public_id: str, admin: sqlite3.Row = Depends(require_admin),
                          conn: sqlite3.Connection = Depends(db_conn)):
    row = _snapshot_row(conn, public_id)
    now = models.utcnow()
    delete_after = models.format_ts(models.parse_ts(now) + timedelta(hours=24))
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = _snapshot_row(conn, public_id)
        if row["state"] != "saved":
            raise DaolabError("invalid_state", 409, "only saved snapshots can be held", {"public_id": public_id, "state": row["state"]})
        cur = conn.execute(
            """UPDATE snapshots SET delete_after=?, delete_requested_by=?, hold_approval_id=NULL,
                                     updated_at=? WHERE id=? AND state='saved' AND hold_approval_id IS NULL""",
            (delete_after, admin["id"], now, row["id"]))
        if cur.rowcount != 1:
            raise DaolabError("invalid_state", 409, "snapshot cannot be held", {"public_id": public_id})
        models.audit(conn, admin["username"], "snapshot_hold", "snapshot", row["id"],
                     {"public_id": public_id, "admin": True})
        conn.execute("COMMIT")
    except DaolabError:
        conn.execute("ROLLBACK"); raise
    except Exception:
        conn.execute("ROLLBACK"); raise
    return _snapshot_object(conn, conn.execute(
        "SELECT * FROM snapshots WHERE public_id=?", (public_id,)).fetchone())

@app.post("/admin/setups/{name}/snapshots")
def admin_setup_snapshots(name: str, body: SetupSnapshots,
                          admin: sqlite3.Row = Depends(require_admin),
                          conn: sqlite3.Connection = Depends(db_conn)):
    setup = models.setup_by_name(conn, name)
    if setup is None:
        raise DaolabError("not_found", 404, f"unknown setup: {name}", {"setup": name})
    conn.execute("BEGIN IMMEDIATE")
    try:
        if not body.enabled:
            in_use = conn.execute(
                """SELECT 1 FROM reservations WHERE setup_id=? AND state IN
                   ('queued','provisioning','ready','active','cleaning') AND save_snapshot=1
                   LIMIT 1""", (setup["id"],)).fetchone()
            if in_use:
                raise DaolabError("snapshots_in_use", 409,
                                  "snapshots in use; drain before disabling", {"setup": name})
        conn.execute("UPDATE setups SET snapshot_enabled=? WHERE id=?",
                     (1 if body.enabled else 0, setup["id"]))
        models.audit(conn, admin["username"], "setup_snapshots", "setup", setup["id"],
                     {"setup": name, "enabled": bool(body.enabled)})
        conn.execute("COMMIT")
    except DaolabError:
        conn.execute("ROLLBACK"); raise
    except Exception:
        conn.execute("ROLLBACK"); raise
    row = models.setup_by_name(conn, name)
    return {"name": row["name"], "snapshot_enabled": bool(row["snapshot_enabled"])}

# ---- restore (B-108b) -------------------------------------------------------
# The owner hands S (unwrapped from key.age on their own machine) to the API for one restore.
# Everything that can refuse is checked BEFORE the ticket exists; S is never logged, echoed,
# stored in the DB or passed on except into the 0600 tmpfs ticket (B-107). The engine's restore
# job (B-110) takes the ticket and re-checks all of this when it runs.

TICKET_MOUNTINFO = tickets.DEFAULT_MOUNTINFO     # the mount table tickets.write checks (tests)
_S_B64_MAX = 256                                 # S is 74 ASCII chars: 100 in base64 (+ "\n")

def _restore_busy(conn, setup_id: int) -> bool:
    """A pending or running deploy / cleanup / reconcile / restore job on the setup. Pending
    counts too: a second restore request while the first job waits would write a second ticket
    for the same snapshot, and the engine's take refuses both (ticket:ambiguous)."""
    marks = ", ".join("?" for _ in models.MUTATING_JOB_KINDS)
    return conn.execute(
        f"""SELECT 1 FROM jobs j JOIN reservations r ON r.id = j.reservation_id
            WHERE r.setup_id = ? AND j.state IN ('pending', 'running') AND j.kind IN ({marks})
            LIMIT 1""", (setup_id, *models.MUTATING_JOB_KINDS)).fetchone() is not None

def _restore_refusal(conn, row, snap) -> DaolabError | None:
    """Why this reservation can't restore this snapshot now (None: it can). Fixed texts only."""
    if row["state"] != "active":
        return DaolabError("invalid_state", 409,
                           f"cannot restore into a reservation in state {row['state']}",
                           {"state": row["state"]})
    pid = snap["public_id"]
    if snap["state"] != "saved":
        return DaolabError("snapshot_not_saved", 409, "snapshot is not saved",
                           {"public_id": pid, "state": snap["state"]})
    if snap["delete_after"] is not None:
        return DaolabError("snapshot_held", 409, "snapshot is held for deletion",
                           {"public_id": pid})
    if snap["setup_id"] != row["setup_id"]:
        return DaolabError("snapshot_wrong_setup", 409,
                           "snapshot was saved on another setup", {"public_id": pid})
    setup = conn.execute("SELECT snapshot_enabled FROM setups WHERE id = ?",
                         (row["setup_id"],)).fetchone()
    if setup is None or setup["snapshot_enabled"] != 1:
        return DaolabError("snapshots_disabled", 409, "snapshots are off on this setup",
                           {"public_id": pid})
    if _restore_busy(conn, row["setup_id"]):
        return DaolabError("busy", 409, "the setup is busy with another job; retry later",
                           {"id": row["id"]})
    return None

def _hdr_recipient(snap) -> str:
    """hdr.json's s_recipient: the recipient S must have (design §5.8)."""
    pid = snap["public_id"]
    path = snapshots.paths(config.settings.snapshot_root, snap["user_id"], pid)["hdr"]
    if not os.path.isfile(path):
        raise DaolabError("not_found", 404, "snapshot file missing", {"public_id": pid})
    try:
        with open(path, encoding="utf-8") as fh:
            hdr = json.load(fh)
    except (OSError, ValueError):
        hdr = None
    rcpt = hdr.get("s_recipient") if isinstance(hdr, dict) else None
    if not isinstance(rcpt, str) or agecli.RECIPIENT_RE.fullmatch(rcpt) is None:
        raise DaolabError("snapshot_bad_header", 409, "snapshot header is invalid",
                          {"public_id": pid})
    return rcpt

def _decode_s(value: str) -> bytes:
    """S from s_b64: base64 of one age identity, at most one trailing newline. Any other input is
    the same fixed 422; neither the value nor any part of it is ever in the answer or a log."""
    try:
        if len(value) > _S_B64_MAX:
            raise ValueError
        text = base64.b64decode(value, validate=True).decode("ascii")
    except (binascii.Error, ValueError):           # UnicodeDecodeError is a ValueError
        raise DaolabError("validation_error", 422, "s_b64: invalid") from None
    if text.endswith("\n"):
        text = text[:-1]
    if agecli.IDENTITY_RE.fullmatch(text) is None:
        raise DaolabError("validation_error", 422, "s_b64: invalid")
    return text.encode("ascii")

@app.post("/reservations/{res_id}/restore", status_code=202)
def restore_reservation(res_id: int, body: RestoreRequest,
                        user: sqlite3.Row = Depends(current_user),
                        conn: sqlite3.Connection = Depends(db_conn)):
    """Owner restores one of their saved snapshots into the live home (B-108b, design §6,
    Q-RESTORE): the reservation is `active`, the snapshot is theirs, `saved`, unheld and of this
    setup, the setup has snapshots on, no mutating job is pending or running on it (else
    `409 busy`; retry), the swap is safe, and S opens the snapshot (its recipient is hdr.json's
    s_recipient; else `422 snapshot_key_mismatch`, before any ticket exists). Then the ticket is
    written and a `restore` job created in one transaction: `202 {job_id}`."""
    row = _owned_reservation(conn, res_id, user)
    if row["user_id"] != user["id"]:               # owner only: an admin holds no user's S
        raise DaolabError("forbidden", 403, "not your reservation", {"id": res_id})
    if tickets.PUBLIC_ID_RE.fullmatch(body.public_id) is None:
        raise DaolabError("validation_error", 422, "public_id: invalid")
    snap = conn.execute("SELECT * FROM snapshots WHERE public_id = ?",
                        (body.public_id,)).fetchone()
    if snap is None or snap["user_id"] != user["id"]:
        raise DaolabError("not_found", 404, f"unknown snapshot: {body.public_id}",
                          {"public_id": body.public_id})
    refusal = _restore_refusal(conn, row, snap)
    if refusal is not None:
        raise refusal
    try:
        hostcheck.require_safe_swap()              # E-2/Q-SWAP: before S is in this process
    except hostcheck.HostCheckError as exc:
        raise DaolabError("swap_unsafe", 503, str(exc)) from None
    want = _hdr_recipient(snap)
    s = _decode_s(body.s_b64)
    try:
        try:
            have = agecli.recipient_of(s)
        except agecli.AgeError as exc:
            raise DaolabError("age_unavailable", 503, exc.message) from None
        if have != want:
            raise DaolabError("snapshot_key_mismatch", 422,
                              "this key does not open the snapshot",
                              {"public_id": snap["public_id"]})
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = models.reservation_by_id(conn, res_id)        # the engine may have moved it
            snap = conn.execute("SELECT * FROM snapshots WHERE id = ?", (snap["id"],)).fetchone()
            if snap is None:
                raise DaolabError("not_found", 404, f"unknown snapshot: {body.public_id}",
                                  {"public_id": body.public_id})
            refusal = _restore_refusal(conn, row, snap)
            if refusal is not None:
                raise refusal
            try:
                tickets.write(user["id"], snap["public_id"], s, mountinfo=TICKET_MOUNTINFO)
            except hostcheck.HostCheckError as exc:
                raise DaolabError("swap_unsafe", 503, str(exc)) from None
            except tickets.TicketError as exc:
                raise DaolabError("ticket_unavailable", 503, str(exc)) from None
            job_id = models.create_job(conn, res_id, "restore", snapshot_id=snap["id"])
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        del s                                      # Python can't zero memory; drop the reference
    return {"job_id": job_id}

def _page(name: str) -> FileResponse:
    return FileResponse(os.path.join(config.settings.dashboard_dir, name), media_type="text/html",
                        headers={"Content-Security-Policy-Report-Only": PAGE_CSP})

@app.get("/")
def index():
    return _page("user.html")

@app.get("/user.html")
def user_page():
    return _page("user.html")

@app.get("/admin.html")
def admin_page():
    return _page("admin.html")

@app.get("/dashboard/snapshots.js")
def dashboard_snapshots_js():
    return FileResponse(os.path.join(config.settings.dashboard_dir, "snapshots.js"),
                        media_type="application/javascript",
                        headers={"Content-Security-Policy-Report-Only": PAGE_CSP})
