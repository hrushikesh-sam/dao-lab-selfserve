"""sqlite helpers — the only code touching JSON-in-TEXT columns and timestamps."""
import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from typing import NamedTuple

from . import migrations

SCHEMA_PATH = os.path.join(os.path.dirname(__file__), "schema.sql")

# Reservation states (plan/09 §10). `cleaning` replaced `tearing_down` and `quarantined`
# (cleanup left residue) is new in B-21; the DB CHECK is kept in step by migration 6.
RESERVATION_STATES = ("queued", "provisioning", "ready", "active", "cleaning", "quarantined",
                      "released", "failed")
BUSY_STATES = ("queued", "provisioning", "ready", "active", "cleaning", "quarantined")
HELD_STATES = ("provisioning", "ready", "active", "cleaning", "quarantined")
TERMINAL_STATES = ("released", "failed")
# Per-user quota buckets (B-15): a reservation is "live" while it owns a setup (deploying or
# deployed) and "future" while it is only booked. plan/09 §4 caps these at 1 and 2.
LIVE_RESERVATION_STATES = ("provisioning", "ready", "active")
FUTURE_RESERVATION_STATES = ("queued",)


def connect(db_path: str | None = None) -> sqlite3.Connection:
    if db_path is None:
        from . import config
        db_path = config.settings.db_path
    conn = sqlite3.connect(db_path, isolation_level=None, check_same_thread=False)  # autocommit; explicit BEGIN where needed (FastAPI deps and handlers may run on different threadpool threads)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(conn: sqlite3.Connection) -> list[int]:
    """Bring the DB to the latest schema without touching existing data: apply the
    baseline (schema.sql, all IF NOT EXISTS), then pending migrations. Returns the
    migration versions applied this call — empty means nothing changed (idempotent)."""
    with open(SCHEMA_PATH) as f:
        conn.executescript(f.read())
    return migrations.apply(conn)


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ts(text: str) -> datetime:
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def to_json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def from_json(text: str):
    return json.loads(text)


def insert(conn: sqlite3.Connection, table: str, row: dict) -> int:
    now = utcnow()
    row = {**row, "created_at": now, "updated_at": now}
    cols = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    cur = conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", list(row.values()))
    assert cur.lastrowid is not None, f"insert into {table} returned no rowid"
    return cur.lastrowid


def update(conn: sqlite3.Connection, table: str, row_id: int, changes: dict) -> None:
    changes = {**changes, "updated_at": utcnow()}
    assign = ", ".join(f"{k} = ?" for k in changes)
    conn.execute(f"UPDATE {table} SET {assign} WHERE id = ?", [*changes.values(), row_id])


# ---- typed row helpers -----------------------------------------------------

def user_by_token_hash(conn, token_hash: str):
    return conn.execute("SELECT * FROM users WHERE token_hash = ?", (token_hash,)).fetchone()


def user_by_id(conn, user_id: int):
    return conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()


def list_users(conn) -> list[dict]:
    rows = conn.execute(
        """SELECT u.id, u.username, u.role, u.enabled, u.created_at,
                  (SELECT COUNT(*) FROM reservations r
                   WHERE r.user_id = u.id AND r.state NOT IN ('released', 'failed'))
                  AS active_reservations
           FROM users u ORDER BY u.id"""
    ).fetchall()
    return [dict(r) | {"enabled": bool(r["enabled"])} for r in rows]


def usecase_by_id(conn, usecase_id: int):
    return conn.execute("SELECT * FROM usecases WHERE id = ?", (usecase_id,)).fetchone()


def set_dpu_hw_class(conn, setup_id: int, hw_class: str) -> bool:
    """Record the DPU personality after a successful deploy (invariant 6, plan/01). Targets
    the same DPU member the scheduler reads (first `dpu` resource by name); returns False if
    the setup has none."""
    row = conn.execute(
        "SELECT id FROM resources WHERE setup_id = ? AND kind = 'dpu' ORDER BY name LIMIT 1",
        (setup_id,)).fetchone()
    if row is None:
        return False
    update(conn, "resources", row["id"], {"hw_class": hw_class})
    return True


def usecase_by_name(conn, name: str):
    return conn.execute("SELECT * FROM usecases WHERE name = ?", (name,)).fetchone()


def list_usecases(conn):
    return conn.execute("SELECT * FROM usecases ORDER BY id").fetchall()


def setup_by_name(conn, name: str):
    return conn.execute("SELECT * FROM setups WHERE name = ?", (name,)).fetchone()


def list_setups(conn):
    return conn.execute("SELECT * FROM setups ORDER BY name").fetchall()


def setup_members(conn, setup_id: int):
    return conn.execute(
        "SELECT * FROM resources WHERE setup_id = ? ORDER BY name", (setup_id,)
    ).fetchall()


def setup_vm_hosts(conn, setup_id: int) -> set[str]:
    rows = conn.execute("SELECT DISTINCT host FROM resources WHERE setup_id = ?", (setup_id,))
    return {r["host"] for r in rows}


def reservation_by_id(conn, res_id: int):
    return conn.execute("SELECT * FROM reservations WHERE id = ?", (res_id,)).fetchone()


def count_user_reservations(conn, user_id: int, states: tuple[str, ...]) -> int:
    if not states:
        return 0
    marks = ", ".join("?" for _ in states)
    return conn.execute(
        f"SELECT COUNT(*) AS n FROM reservations WHERE user_id = ? AND state IN ({marks})",
        (user_id, *states)).fetchone()["n"]


def list_reservations(conn, user_id: int | None = None):
    if user_id is None:
        return conn.execute(
            "SELECT * FROM reservations ORDER BY created_at DESC, id DESC"
        ).fetchall()
    return conn.execute(
        "SELECT * FROM reservations WHERE user_id = ? ORDER BY created_at DESC, id DESC",
        (user_id,),
    ).fetchall()


def held_by(conn, setup_id: int):
    marks = ", ".join("?" for _ in HELD_STATES)
    return conn.execute(
        f"""SELECT * FROM reservations WHERE setup_id = ? AND state IN ({marks})
            ORDER BY start_at, id LIMIT 1""",
        (setup_id, *HELD_STATES),
    ).fetchone()


def queued_for(conn, setup_id: int):
    return conn.execute(
        "SELECT * FROM reservations WHERE setup_id = ? AND state = 'queued' ORDER BY start_at, id",
        (setup_id,),
    ).fetchall()


def vms_for_reservation(conn, res_id: int):
    return conn.execute(
        "SELECT * FROM vms WHERE reservation_id = ? ORDER BY id", (res_id,)
    ).fetchall()


def vm_by_role(conn, res_id: int, role: str):
    return conn.execute(
        "SELECT * FROM vms WHERE reservation_id = ? AND role = ?", (res_id, role)
    ).fetchone()


def set_vm_ip(conn, vm_id: int, ip: str) -> None:
    update(conn, "vms", vm_id, {"ip": ip})


def vm_name(res_id: int, role: str) -> str:
    """The XCP-ng name (and tag prefix) of a reservation's VM: `daolab-r<id>-<role>`."""
    return f"daolab-r{res_id}-{role}"


def _member_of_kind(members, kind: str):
    return next((m for m in members if m["kind"] == kind), None)


def planned_vms(conn, res) -> list[dict]:
    """The `vms` rows a reservation will have (plan/04 step (d)), resolved against its setup:

      * `on: dpu`      -> host = the DPU member's name, no template, no VM name;
      * `on: dpu_host` -> host = the XCP-ng host of the DPU member;
      * `on: tg_host`  -> host = the XCP-ng host of the NIC member;
      * diy            -> one VM per host of `diy_templates`, the host name as the role.

    A role whose member the setup lacks is left out (capability matching should make that
    impossible; the deploy then fails on the missing VM instead of the engine crashing)."""
    members = setup_members(conn, res["setup_id"])
    out = []
    if res["diy"]:
        for host, template in sorted(from_json(res["diy_templates"] or "{}").items()):
            out.append({"role": host, "host": host, "template": template,
                        "name": vm_name(res["id"], host)})
        return out
    uc = usecase_by_id(conn, res["usecase_id"])
    roles = from_json(uc["roles"]) if uc["roles"] else {}
    dpu = _member_of_kind(members, "dpu")
    nic = _member_of_kind(members, "nic")
    for role, spec in roles.items():
        on = spec.get("on")
        if on == "dpu" and dpu is not None:
            out.append({"role": role, "host": dpu["name"], "template": None, "name": None})
        elif on in ("dpu_host", "tg_host"):
            member = dpu if on == "dpu_host" else nic
            if member is not None:
                out.append({"role": role, "host": member["host"], "template": spec.get("vm"),
                            "name": vm_name(res["id"], role)})
    return out


def create_vms(conn, res_id: int) -> int:
    """Insert the reservation's `vms` rows (ip NULL) before any playbook runs, so the
    `/internal/vm-ip` and `/internal/leases` callbacks always find their (reservation, role).
    Idempotent: existing rows are kept. Returns how many rows were added."""
    res = reservation_by_id(conn, res_id)
    added = 0
    for vm in planned_vms(conn, res):
        if vm_by_role(conn, res_id, vm["role"]) is None:
            insert(conn, "vms", {"reservation_id": res_id, **vm})
            added += 1
    return added


ACCESS_LOGIN = "lab"           # the DPU login users get (playbooks/roles/dpu_access)


# ---- user-controlled text that ansible would otherwise template (P-0 / F-1) --------------------
#
# Extra vars are re-templated by ansible wherever a playbook renders them, so a value such as
# `{{ lookup('pipe', ...) }}` runs on the controller. Everything a user can write that ends up in
# the runner's extravars is therefore checked against a closed ASCII allowlist: here (shared by
# the API, the add-user CLI and the chokepoint below).

_SSH_KEY_TYPES = (r"(?:ssh-(?:ed25519|rsa)|ecdsa-sha2-nistp(?:256|384|521)"
                  r"|sk-(?:ssh-ed25519|ecdsa-sha2-nistp256)@openssh\.com)")
# type, base64 body, optional comment of 1..128 ASCII characters that neither starts nor ends with
# a space. No braces, no control characters, no non-ASCII: `fullmatch` only.
_SSH_KEY_LINE = re.compile(
    _SSH_KEY_TYPES + r" [A-Za-z0-9+/]+={0,2}"
    r"(?: [A-Za-z0-9._@+=:/,()-](?:[A-Za-z0-9 ._@+=:/,()-]{0,126}[A-Za-z0-9._@+=:/,()-])?)?")
_TEMPLATE_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9 ._()+:@-]{0,126}[A-Za-z0-9._)+:@-])?")
_IDENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
UNSAFE_TEMPLATE_NAME = "invalid-template-rejected"     # what a poisoned stored template becomes


def ssh_key_line_ok(line) -> bool:
    """One SSH public-key line, whole (`fullmatch`: no trailing newline or space survives)."""
    return isinstance(line, str) and _SSH_KEY_LINE.fullmatch(line) is not None


def ssh_key_lines(blob: str) -> list[str]:
    """The non-blank lines of a pasted key blob. Lines end at `\\n` or `\\r\\n` only (anything
    else, a lone CR, NEL, U+2028, ..., stays in its line and fails `ssh_key_line_ok`); spaces and
    tabs around a line are dropped."""
    out = (ln.strip(" \t") for ln in re.split(r"\r?\n", blob))
    return [ln for ln in out if ln]


def clean_ssh_keys(blob):
    """`blob` with only its valid key lines left (comment lines go too). None stays None."""
    if blob is None:
        return None
    return "\n".join(ln for ln in ssh_key_lines(blob) if ssh_key_line_ok(ln))


def template_name_ok(value) -> bool:
    return isinstance(value, str) and _TEMPLATE_NAME.fullmatch(value) is not None


def ident_ok(value) -> bool:
    return isinstance(value, str) and _IDENT.fullmatch(value) is not None


# P-0c (EXTRAVAR-MATRIX row 25): a VM name read back from Xen Orchestra used to be handed back to ansible
# as an extra var, which ansible re-templates; since P-0d only the XO id travels (below), and the name stays
# in Python for the reservation id. Only names of exactly the shape the platform makes are accepted
# ('daolab-r' ~ id ~ '-' ~ role, plan_vms.yml; a role is an `_IDENT`).
# P-0e: the id is bounded to 18 ASCII digits, so int(id) always fits SQLite's 64-bit INTEGER and
# Python's int-from-string limit; an unbounded id made the orphan sweep raise on every tick.
VM_NAME = re.compile(r"daolab-r[0-9]{1,18}-[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def vm_name_ok(name) -> bool:
    return isinstance(name, str) and VM_NAME.fullmatch(name) is not None


def split_vm_names(names) -> tuple[list[str], int]:
    """(the valid names in order, how many were dropped). Callers log the count, never a name."""
    names = list(names or [])
    kept = [n for n in names if vm_name_ok(n)]
    return kept, len(names) - len(kept)


# P-0d (row 25 hardening): the orphan sweep destroys by Xen Orchestra VM id, never by name. A name stays in
# Python (the engine reads the reservation id from it); only the id goes to ansible, in a file the playbook
# reads with lookup() (data, never templated). XO's VM id is the xapi UUID, lowercase. The same pattern is
# `daolab_vm_id_re` in playbooks/group_vars/all.yml (tests/test_vm_ids.py keeps the two in sync).
VM_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class TaggedVm(NamedTuple):
    """A daolab-tagged VM as listed by Xen Orchestra: its XO id and its (strict) name."""
    id: str
    name: str


def vm_id_ok(vm_id) -> bool:
    return isinstance(vm_id, str) and VM_ID.fullmatch(vm_id) is not None


def split_vm_ids(ids) -> tuple[list[str], int]:
    """(the valid ids in order, each once; how many were invalid). A repeated id is kept once and not
    counted (two hosts of one pool list the same VM). Callers log the count, never an id."""
    ids = list(ids or [])
    valid = [i for i in ids if vm_id_ok(i)]
    return list(dict.fromkeys(valid)), len(ids) - len(valid)


def split_vm_ids_detail(ids) -> tuple[list[str], int, int]:
    """split_vm_ids, with the invalid ids counted in two kinds for the logs: (kept, not even a valid
    VM name, a valid VM name but not an id)."""
    ids = list(ids or [])
    kept, _ = split_vm_ids(ids)
    bad = [i for i in ids if not vm_id_ok(i)]
    bad_names = sum(1 for i in bad if not vm_name_ok(i))
    return kept, bad_names, len(bad) - bad_names


def classify_tagged_vms(rows) -> tuple[list[TaggedVm], int, int]:
    """(the listed VMs whose id AND name are valid, in order, each id once; how many rows have an invalid
    name; how many have a valid name but an invalid id). A row is a TaggedVm or an {"id", "name"}
    mapping; a bare name string (the pre-P-0d contract) has no id. A repeated id is kept once (its
    first row) and not counted. Callers log the counts, never a row."""
    kept: dict[str, TaggedVm] = {}
    bad_names = bad_ids = 0
    for r in list(rows or []):
        if isinstance(r, TaggedVm):
            vm_id, name = r.id, r.name
        elif isinstance(r, dict):
            vm_id, name = r.get("id"), r.get("name")
        elif isinstance(r, str):
            vm_id, name = None, r
        else:
            vm_id = name = None
        if not vm_name_ok(name):
            bad_names += 1
        elif not vm_id_ok(vm_id):
            bad_ids += 1
        elif vm_id not in kept:
            kept[vm_id] = TaggedVm(vm_id, name)
    return list(kept.values()), bad_names, bad_ids


def split_tagged_vms(rows) -> tuple[list[TaggedVm], int]:
    """(the listed VMs whose id AND name are valid, in order, each id once; how many were invalid).
    A repeated id is kept once and not counted. See classify_tagged_vms."""
    kept, bad_names, bad_ids = classify_tagged_vms(rows)
    return kept, bad_names + bad_ids


def access_keys(res, user) -> str:
    """The SSH key(s) that open this reservation: the one given at deploy, else - unless the
    owner asked for a password instead - their registered key. Only valid key lines come out,
    whatever is stored: a row written before P-0 cannot carry text to ansible."""
    if res["ssh_pubkey"] is not None:
        return clean_ssh_keys(res["ssh_pubkey"])
    return "" if res["access_password"] is not None else clean_ssh_keys(user["ssh_pubkey"])


def access_fields(res, user) -> dict:
    """The access part of the runner context: `ssh_pubkey` (may be empty in password mode),
    `access_password` (None in key mode), the login, `access_until` (end_at as a unix time:
    the keys stop working then, sshd `expiry-time`) and `access_expires` - the day after
    end_at, the account's expiry backstop if a cleanup never runs."""
    from datetime import timedelta
    end = parse_ts(res["end_at"])
    return {"ssh_pubkey": access_keys(res, user), "access_password": res["access_password"],
            "access_login": ACCESS_LOGIN, "access_until": int(end.timestamp()),
            "access_expires": (end + timedelta(days=1)).date().isoformat()}


def wipe_access_passwords(conn) -> int:
    """Forget the generated passwords of reservations that are over (the account is locked
    by then anyway). Returns how many were wiped."""
    cur = conn.execute("UPDATE reservations SET access_password = NULL "
                       "WHERE access_password IS NOT NULL AND state IN ('released', 'failed')")
    return cur.rowcount


def _safe_template(value):
    """A template name as stored, or UNSAFE_TEMPLATE_NAME (which no pool has, so the deploy fails
    at its own template check) when it is not a plain name. None (no template) stays None."""
    return value if value is None or template_name_ok(value) else UNSAFE_TEMPLATE_NAME


def _safe_templates(templates) -> dict:
    """diy `templates` for the runner: host -> template name. A host that is not a plain
    identifier is dropped (the deploy then fails on the missing VM), a bad name is neutralised."""
    if not isinstance(templates, dict):
        return {}
    return {h: _safe_template(t) if t is not None else UNSAFE_TEMPLATE_NAME
            for h, t in templates.items() if ident_ok(h)}


def reservation_context(conn, res_id: int) -> dict:
    """Everything a runner needs about one reservation, read once by the engine so the runner
    never touches the DB. Keys follow the playbook extravars (plan/04 runner contract):
    `reservation_id`, `usecase`, `setup`, `user`, `ssh_pubkey`, `hw_class`, `diy`,
    `templates`; plus `id` (what every runner function reads), the use case's `roles` and
    `verify`, the setup `members`, the reservation's `vms` and its live `leases` (IPs)."""
    r = reservation_by_id(conn, res_id)
    user = user_by_id(conn, r["user_id"])
    uc = usecase_by_id(conn, r["usecase_id"])
    setup = conn.execute("SELECT name FROM setups WHERE id = ?", (r["setup_id"],)).fetchone()
    return {
        **access_fields(r, user),
        "id": r["id"], "reservation_id": r["id"], "state": r["state"],
        "start_at": r["start_at"], "end_at": r["end_at"],
        "usecase": uc["name"], "setup": setup["name"],
        "user": user["username"],
        "hw_class": uc["hw_class"], "diy": bool(r["diy"]),
        "templates": _safe_templates(from_json(r["diy_templates"]) if r["diy_templates"] else {}),
        "roles": from_json(uc["roles"]) if uc["roles"] else {},
        "verify": from_json(uc["verify"]) if uc["verify"] else {},
        "members": [{"name": m["name"], "kind": m["kind"], "host": m["host"]}
                    for m in setup_members(conn, r["setup_id"])],
        "vms": [{"role": v["role"], "host": v["host"], "template": _safe_template(v["template"]),
                 "name": v["name"], "ip": v["ip"]} for v in vms_for_reservation(conn, res_id)
                if all(x is None or ident_ok(x) for x in (v["role"], v["host"], v["name"]))],
        "leases": [l["ip"] for l in ip_leases_for_reservation(conn, res_id)
                   if l["state"] != "released"],
    }


# ---- IP pools / leases (B-40) ----------------------------------------------

def ip_pool_by_name(conn, name: str):
    return conn.execute("SELECT * FROM ip_pools WHERE name = ?", (name,)).fetchone()


def list_ip_pools(conn):
    return conn.execute("SELECT * FROM ip_pools ORDER BY name").fetchall()


def live_leases(conn, pool_id: int):
    """Leases that still occupy an address: leased or quarantined, never released."""
    return conn.execute(
        "SELECT * FROM ip_leases WHERE pool_id = ? AND state != 'released' ORDER BY ip",
        (pool_id,)).fetchall()


def ip_lease_by_role(conn, res_id: int, role: str):
    """The `leased` row of (reservation, role), or None. There is at most one (migration 7);
    quarantined rows of the same role (a swapped-out conflicting address) are not returned."""
    return conn.execute(
        """SELECT * FROM ip_leases WHERE reservation_id = ? AND role = ? AND state = 'leased'
           ORDER BY id LIMIT 1""", (res_id, role)).fetchone()


def ip_leases_for_reservation(conn, res_id: int):
    return conn.execute(
        "SELECT * FROM ip_leases WHERE reservation_id = ? ORDER BY id", (res_id,)).fetchall()


# ---- setup availability (B-18) ---------------------------------------------

SETUP_AVAILABILITY = ("available", "quarantined", "maintenance")


def set_setup_availability(conn, setup_id: int, availability: str) -> None:
    """Move a setup between available/quarantined/maintenance (CHECK-enforced).
    Booking and placement ignore this; only provisioning starts are gated (B-18)."""
    update(conn, "setups", setup_id, {"availability": availability})


def dirty_reservations(conn, setup_id: int) -> list:
    """Reservations on the setup whose residue is not cleared (B-71): `quarantined` ones, and
    `failed` ones whose latest cleanup / reconcile job failed (residue after the cleanup of a
    failed deploy has no reservation state to go to). The setup stays quarantined while any
    is left."""
    return conn.execute(
        """SELECT r.* FROM reservations r
           WHERE r.setup_id = ? AND (r.state = 'quarantined' OR (r.state = 'failed' AND (
               SELECT j.state FROM jobs j WHERE j.reservation_id = r.id
               AND j.kind IN ('cleanup', 'reconcile') ORDER BY j.id DESC LIMIT 1) = 'failed'))
           ORDER BY r.id""", (setup_id,)).fetchall()


# ---- audit log (B-55) ------------------------------------------------------

AUDIT_ACTIONS = (
    "cancel", "admin_override",                        # written by the API today
    "deploy", "cleanup", "redeploy", "force_clean",    # written by the engine (B-20/B-23)
    "reconcile", "orphan_sweep",                       # engine: B-71/B-72, B-73
    "key_enroll", "key_activate", "approval_request", "approval_decide",
    "key_reset_execute", "key_reset_noop", "approval_cancel",
    "snapshot_capture", "snapshot_delete",             # B-109c (snapshot_delete: B-108a reuses it)
    "snapshot_hold", "snapshot_hold_cancel", "setup_snapshots",  # B-108a
    "snapshot_restore",                                # B-110
    "tripwire_accept", "tripwire_rebaseline",          # B-112b-2 (class, count, version only)
    "home_discard_execute",                            # X-WIRE-2 (approval, setup id, status)
    "key_rotate_confirm", "snapshot_rewrap",           # B-106b (key and snapshot ids only)
)


def audit(conn, actor: str, action: str, object_type: str | None = None,
          object_id: int | None = None, detail=None, trace_id: str | None = None) -> int:
    """Append one audit event. This is the *only* writer for audit_events and there is no
    update or delete helper, so the table is append-only by construction (plan/09 §11).
    `detail` is JSON-serialised; `actor` is a username or a system name like 'engine'."""
    cur = conn.execute(
        """INSERT INTO audit_events (actor, action, object_type, object_id, detail,
                                     trace_id, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (actor, action, object_type, object_id,
         to_json(detail) if detail is not None else None, trace_id, utcnow()))
    return cur.lastrowid


def list_audit_events(conn, limit: int = 100) -> list:
    """Newest-first slice of the audit log (raw rows; `detail` is JSON text)."""
    return conn.execute(
        "SELECT * FROM audit_events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()


# ---- health snapshots (B-67) ---------------------------------------------------

def health_snapshot(conn, res_id: int):
    return conn.execute("SELECT * FROM health_snapshots WHERE reservation_id = ?",
                        (res_id,)).fetchone()


def save_health_snapshot(conn, res_id: int, verdict: dict) -> str | None:
    """Store `verdict` (health.verdict_object) as the reservation's latest snapshot, replacing
    the previous one. Returns the previous verdict (None if there was none); `changed_at`
    only moves when the verdict differs from it."""
    prev = health_snapshot(conn, res_id)
    now = utcnow()
    row = {"verdict": verdict["verdict"], "reason": verdict.get("reason"),
           "checks": to_json(verdict.get("checks", [])), "last_seen": verdict.get("last_seen"),
           "evaluated_at": verdict.get("evaluated_at") or now}
    if prev is None:
        conn.execute(
            """INSERT INTO health_snapshots (reservation_id, verdict, reason, checks, last_seen,
                                             evaluated_at, changed_at, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (res_id, row["verdict"], row["reason"], row["checks"], row["last_seen"],
             row["evaluated_at"], now, now, now))
        return None
    changed = now if prev["verdict"] != row["verdict"] else prev["changed_at"]
    conn.execute(
        """UPDATE health_snapshots SET verdict = ?, reason = ?, checks = ?, last_seen = ?,
                  evaluated_at = ?, changed_at = ?, updated_at = ? WHERE reservation_id = ?""",
        (row["verdict"], row["reason"], row["checks"], row["last_seen"], row["evaluated_at"],
         changed, now, res_id))
    return prev["verdict"]


# ---- jobs (B-20) -------------------------------------------------------------

# B-110: `restore` (migration 14 already allows it in the jobs.kind CHECK) writes the owner's
# /home/lab during an active slot, so it is single-flight with the other mutating kinds.
JOB_KINDS = ("deploy", "cleanup", "health_probe", "reconcile", "restore")
MUTATING_JOB_KINDS = ("deploy", "cleanup", "reconcile", "restore")   # health probes are read-only (B-24)
JOB_STATES = ("pending", "running", "succeeded", "failed")
JOB_TERMINAL_STATES = ("succeeded", "failed")
STEP_STATES = ("ok", "failed", "skipped")

# plan/09 §6: pending -> running -> succeeded | failed, nothing else. A failed job is final;
# a retry is a *new* job row with attempt + 1 (create_job). The one explicit exception is crash
# recovery (B-26): requeue_job puts a stale `running` job back to `pending`; it is not a
# transition_job move.
JOB_TRANSITIONS = {
    "pending": ("running",),
    "running": ("succeeded", "failed"),
    "succeeded": (),
    "failed": (),
}


class JobError(Exception):
    """An illegal job operation: bad kind, bad transition, or the row changed under us."""


def create_job(conn, reservation_id: int, kind: str, attempt: int = 1,
               trace_id: str | None = None, log_path: str | None = None,
               snapshot_id: int | None = None) -> int:
    """Insert a `pending` job. `attempt` is 1 for the first try; a retry creates a new job
    for the same reservation and kind with attempt + 1 (a failed job is never revived).
    B-110: `snapshot_id` names the snapshot a restore job works on (jobs.snapshot_id, DDL v4.1
    §3.8); it is written only when given, so the row is exactly today's otherwise."""
    if kind not in JOB_KINDS:
        raise JobError(f"unknown job kind {kind!r}; expected one of {JOB_KINDS}")
    if attempt < 1:
        raise JobError(f"attempt must be >= 1, got {attempt}")
    row = {"reservation_id": reservation_id, "kind": kind, "attempt": attempt,
           "trace_id": trace_id, "log_path": log_path}
    if snapshot_id is not None:
        row["snapshot_id"] = snapshot_id
    return insert(conn, "jobs", row)


def job_by_id(conn, job_id: int):
    return conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()


def jobs_for_reservation(conn, res_id: int, kind: str | None = None):
    """A reservation's jobs, oldest first, optionally only one kind."""
    if kind is None:
        return conn.execute(
            "SELECT * FROM jobs WHERE reservation_id = ? ORDER BY id", (res_id,)).fetchall()
    return conn.execute(
        "SELECT * FROM jobs WHERE reservation_id = ? AND kind = ? ORDER BY id",
        (res_id, kind)).fetchall()


def pending_jobs(conn, limit: int | None = None):
    """Jobs waiting to run, oldest first (FIFO) — what an engine tick picks from."""
    sql = "SELECT * FROM jobs WHERE state = 'pending' ORDER BY id"
    if limit is None:
        return conn.execute(sql).fetchall()
    return conn.execute(sql + " LIMIT ?", (limit,)).fetchall()


def running_mutating_job(conn, setup_id: int):
    """The `running` deploy / cleanup / reconcile job on `setup_id`, or None (B-24).

    A job belongs to a setup through its reservation. Health probes are read-only and never
    count; neither do pending or finished jobs. If several are running (they should never be)
    the oldest is returned."""
    marks = ", ".join("?" for _ in MUTATING_JOB_KINDS)
    return conn.execute(
        f"""SELECT j.* FROM jobs j JOIN reservations r ON r.id = j.reservation_id
            WHERE r.setup_id = ? AND j.state = 'running' AND j.kind IN ({marks})
            ORDER BY j.id LIMIT 1""",
        (setup_id, *MUTATING_JOB_KINDS)).fetchone()


def unfinished_cleanup_job(conn, setup_id: int):
    """A pending or running cleanup / reconcile job on `setup_id`, or None (B-94).

    Between a deploy's last failed attempt and the end of its cleanup chain the reservation
    is `failed` — terminal, so `held_by` ignores it — while the setup may still carry the
    residue of the half-finished deploy. `dirty_reservations` only sees the chain's result
    (a cleanup/reconcile that already failed), so it is blind to this window. A job belongs
    to a setup through its reservation; non-terminal reservations are caught by `held_by`
    anyway, so the rule is simply: no new deploy while a cleanup is outstanding."""
    return conn.execute(
        """SELECT j.* FROM jobs j JOIN reservations r ON r.id = j.reservation_id
           WHERE r.setup_id = ? AND j.state IN ('pending', 'running')
           AND j.kind IN ('cleanup', 'reconcile')
           ORDER BY j.id LIMIT 1""", (setup_id,)).fetchone()


def stale_running_jobs(conn, idle_before: str):
    """`running` jobs with no sign of life since before `idle_before` (a timestamp string), oldest
    first (B-26). Every step a runner records bumps `updated_at`, so a deploy that is slow but
    still reporting is never stale; one whose engine died stops reporting."""
    return conn.execute(
        "SELECT * FROM jobs WHERE state = 'running' AND updated_at < ? ORDER BY id",
        (idle_before,)).fetchall()


def requeue_job(conn, job) -> bool:
    """Put a stale `running` job back to `pending` so an engine picks it up again (B-26).

    This is the one allowed way out of `running` that is not `succeeded` or `failed`
    (plan/09 §10): playbooks are idempotent, so replaying the job is safe. The attempt number
    does not change. The steps recorded so far are kept, and a `requeued` marker step is added,
    so a live viewer keeps its place in the list and the history shows what happened. The update
    only applies if the job is still running AND has not recorded anything since `job` was read,
    so a job that came back to life is left alone. Returns True if it was requeued."""
    now = utcnow()
    marker = {"name": "requeued", "state": "skipped", "at": now,
              "detail": f"no activity since {job['updated_at']}; engine presumed dead"}
    steps = to_json([*from_json(job["steps"]), marker])
    cur = conn.execute(
        "UPDATE jobs SET state = 'pending', started_at = NULL, steps = ?, updated_at = ? "
        "WHERE id = ? AND state = 'running' AND updated_at = ? AND steps = ?",
        (steps, now, job["id"], job["updated_at"], job["steps"]))
    return cur.rowcount == 1


def requeue_stale_jobs(conn, idle_before: str) -> list[int]:
    """Requeue every stale running job (see `stale_running_jobs`); returns the ids requeued."""
    return [j["id"] for j in stale_running_jobs(conn, idle_before) if requeue_job(conn, j)]


def set_job_trace_id(conn, job_id: int, trace_id: str) -> bool:
    """Record the OpenTelemetry trace id of a job (B-62); only fills an empty one, so a retry
    that continues an earlier trace keeps it. Returns True if it was written."""
    cur = conn.execute("UPDATE jobs SET trace_id = ?, updated_at = ? "
                       "WHERE id = ? AND trace_id IS NULL", (trace_id, utcnow(), job_id))
    return cur.rowcount == 1


def set_job_log_path(conn, job_id: int, log_path: str) -> None:
    """Point the job at its playbook log (B-84); GET /jobs/{id} shows its tail."""
    conn.execute("UPDATE jobs SET log_path = ?, updated_at = ? WHERE id = ?",
                 (log_path, utcnow(), job_id))


def job_steps(job) -> list[dict]:
    """The parsed `steps` list of a job row."""
    return from_json(job["steps"])


def transition_job(conn, job_id: int, new_state: str, error: str | None = None) -> None:
    """Move a job along pending -> running -> succeeded | failed (compare-and-set).

    Raises JobError for an unknown job, an illegal move, or if another writer changed the
    state between our read and our write (the UPDATE only matches the state we validated).
    `started_at` is stamped on running, `finished_at` on succeeded/failed; `error` is
    recorded only for a failed job."""
    job = job_by_id(conn, job_id)
    if job is None:
        raise JobError(f"no job {job_id}")
    if new_state not in JOB_STATES:
        raise JobError(f"unknown job state {new_state!r}; expected one of {JOB_STATES}")
    if new_state not in JOB_TRANSITIONS[job["state"]]:
        raise JobError(f"job {job_id}: cannot go {job['state']} -> {new_state}")
    if error is not None and new_state != "failed":
        raise JobError(f"job {job_id}: error is only recorded for a failed job")
    now = utcnow()
    changes: dict[str, object] = {"state": new_state, "updated_at": now}
    if new_state == "running":
        changes["started_at"] = now
    else:
        changes["finished_at"] = now
    if new_state == "failed":
        changes["error"] = error
    assign = ", ".join(f"{k} = ?" for k in changes)
    cur = conn.execute(f"UPDATE jobs SET {assign} WHERE id = ? AND state = ?",
                       [*changes.values(), job_id, job["state"]])
    if cur.rowcount != 1:
        raise JobError(f"job {job_id}: state changed concurrently (expected {job['state']})")


def append_job_step(conn, job_id: int, name: str, state: str = "ok",
                    detail: str | None = None) -> dict:
    """Record one finished step on a *running* job; returns the stored step record.

    Steps are appended with a compare-and-set on the current JSON text, so two writers
    never overwrite each other's step, and a job that is no longer running (finished or
    never started) refuses new steps with JobError."""
    if state not in STEP_STATES:
        raise JobError(f"unknown step state {state!r}; expected one of {STEP_STATES}")
    step = {"name": name, "state": state, "at": utcnow()}
    if detail is not None:
        step["detail"] = detail
    for _ in range(50):
        job = job_by_id(conn, job_id)
        if job is None:
            raise JobError(f"no job {job_id}")
        if job["state"] != "running":
            raise JobError(f"job {job_id}: cannot add a step while {job['state']}")
        new_steps = to_json([*from_json(job["steps"]), step])
        cur = conn.execute(
            "UPDATE jobs SET steps = ?, updated_at = ? "
            "WHERE id = ? AND state = 'running' AND steps = ?",
            (new_steps, utcnow(), job_id, job["steps"]))
        if cur.rowcount == 1:
            return step
    raise JobError(f"job {job_id}: could not append step {name!r} (too much contention)")


# ---- reservation state machine (B-21) ----------------------------------------

# plan/09 §10, edge for edge. `failed -> released` happens once the cleanup of a failed
# deploy is verified; `quarantined -> released` after reconcile / force-clean.
RESERVATION_TRANSITIONS = {
    "queued": ("provisioning", "released"),
    "provisioning": ("ready", "failed"),
    "ready": ("active", "cleaning"),
    "active": ("cleaning",),
    "cleaning": ("released", "quarantined"),
    "quarantined": ("released",),
    "failed": ("released",),
    "released": (),
}


class ReservationStateError(Exception):
    """An illegal reservation state change, or the row changed under us."""


def transition_reservation(conn, res_id: int, new_state: str, from_state: str | None = None,
                           failure_reason: str | None = None) -> None:
    """Move a reservation along the plan/09 §10 state machine (compare-and-set).

    Reads the current state, checks the move against RESERVATION_TRANSITIONS and writes with
    `UPDATE ... WHERE id = ? AND state = <the state we validated>`, so a concurrent change
    makes this raise instead of silently overwriting it. Pass `from_state` when the caller
    decided based on an earlier read: if the row is no longer in that state this raises.
    `failure_reason` may be given only when moving to `failed`."""
    row = reservation_by_id(conn, res_id)
    if row is None:
        raise ReservationStateError(f"no reservation {res_id}")
    if new_state not in RESERVATION_STATES:
        raise ReservationStateError(
            f"unknown reservation state {new_state!r}; expected one of {RESERVATION_STATES}")
    current = row["state"]
    if from_state is not None and current != from_state:
        raise ReservationStateError(
            f"reservation {res_id}: expected state {from_state}, found {current}")
    if new_state not in RESERVATION_TRANSITIONS[current]:
        raise ReservationStateError(f"reservation {res_id}: cannot go {current} -> {new_state}")
    if failure_reason is not None and new_state != "failed":
        raise ReservationStateError(
            f"reservation {res_id}: failure_reason is only recorded when moving to failed")
    changes: dict[str, object] = {"state": new_state, "updated_at": utcnow()}
    if new_state == "failed":
        changes["failure_reason"] = failure_reason
    assign = ", ".join(f"{k} = ?" for k in changes)
    cur = conn.execute(f"UPDATE reservations SET {assign} WHERE id = ? AND state = ?",
                       [*changes.values(), res_id, current])
    if cur.rowcount != 1:
        raise ReservationStateError(
            f"reservation {res_id}: state changed concurrently (expected {current})")
