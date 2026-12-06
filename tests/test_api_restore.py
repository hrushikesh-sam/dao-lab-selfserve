"""B-108b: POST /reservations/{id}/restore — the owner hands S to the API for one restore.

p8-task-breakdown.md §8 B-108b and §5.5; DDL v4.1 §4.1-§4.3. The endpoint checks everything it
can BEFORE any ticket exists (owner, active slot, the owner's saved and unheld snapshot on the
same setup, snapshots on, no mutating job on the setup, the swap, S's shape, S against hdr.json's
s_recipient), then writes the ticket (B-107) and creates the restore job (B-110), 202 {job_id}.

The fake S is built at run time and is the canary: it must never be in the DB, a log record, an
HTTP response (422 validation errors included) or any file but the one ticket.
"""
import base64
import dataclasses
import json
import logging
import os

import pytest

from service import agecli, api, config, hostcheck, models
from tests.conftest import mk_setup
from tests.test_snapshots import World, recipient, saved_row

S_RECIPIENT = recipient(41)
OTHER_RECIPIENT = recipient(42)


def fake_identity(tag: str) -> str:
    """An identity of the right shape (never a real key), built from parts at run time."""
    body = (tag + "7" * 58)[:58]
    return "AGE-SECRET-KEY-1" + body


CANARY = fake_identity("CANARYB108B")           # the owner's S: maps to S_RECIPIENT
OTHER_S = fake_identity("OTHERKEYB108B")        # a valid-looking S of another key
FRAGMENT = CANARY[16:30]                         # any part of S is a leak too


def b64(text: str) -> str:
    return base64.b64encode(text.encode("ascii")).decode("ascii")


def auth(token):
    return {"Authorization": f"Bearer {token}"}


class Restore:
    """alice's active reservation on a snapshot-enabled setup, her saved snapshot of that setup
    with a hdr.json naming S_RECIPIENT, a tmpfs-looking 0700 ticket dir, the swap check and
    age-keygen faked (calls recorded by count only)."""

    def __init__(self, api_env, tmp_path, monkeypatch):
        self.env, self.c, self.db = api_env, api_env.client, api_env.conn
        self.tmp = tmp_path
        if not hasattr(os, "geteuid"):
            monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
        tdir = tmp_path / "tickets"
        tdir.mkdir(mode=0o700)
        os.chmod(tdir, 0o700)
        self.tdir = tdir
        s = dataclasses.replace(config.settings, snapshot_root=str(tmp_path / "snaps"),
                                ticket_dir=str(tdir))
        monkeypatch.setattr(config, "settings", s)
        mi = tmp_path / "mountinfo"
        mi.write_text(f"30 1 0:40 / {tmp_path} rw,nosuid - tmpfs tmpfs rw\n")
        monkeypatch.setattr(api, "TICKET_MOUNTINFO", str(mi), raising=False)
        self.swap_calls, self.recipient_calls = [], []
        self.swap_ok = True

        def require_safe_swap(*a, **k):
            self.swap_calls.append(1)
            if not self.swap_ok:
                raise hostcheck.HostCheckError(hostcheck.UNSAFE)

        def recipient_of(identity):
            self.recipient_calls.append(len(identity))
            text = identity.decode("ascii").strip()
            return S_RECIPIENT if text == CANARY else OTHER_RECIPIENT

        monkeypatch.setattr(hostcheck, "require_safe_swap", require_safe_swap)
        monkeypatch.setattr(agecli, "recipient_of", recipient_of)
        self.w = World(self.db, s.snapshot_root, state="active", owner="alice")
        self.rid = self.w.rid
        self.sid, self.pid = self.saved("2026-11-20T08:00:00Z")

    def saved(self, created_at, s_recipient=S_RECIPIENT, **kw):
        sid, pid = saved_row(self.w, created_at, **kw)
        hdr = {"format": "daolab-snapshot/1", "compression": "gzip", "public_id": pid,
               "user_id": kw.get("user_id") or self.w.uid, "setup": "tb", "hw_class": "c",
               "usecase": "uc", "created_at": created_at, "raw_bytes": 1,
               "age_sha256": "0" * 64, "s_recipient": s_recipient, "profile": None}
        row = self.db.execute("SELECT * FROM snapshots WHERE id = ?", (sid,)).fetchone()
        from service import snapshots
        with open(snapshots.paths(self.w.root, row["user_id"], pid)["hdr"], "w") as fh:
            json.dump(hdr, fh)
        return sid, pid

    def post(self, body=None, token=None, rid=None):
        if body is None:
            body = {"public_id": self.pid, "s_b64": b64(CANARY)}
        return self.c.post(f"/reservations/{rid or self.rid}/restore",
                           headers=auth(token or self.env.user_token), json=body)

    def tickets(self):
        return sorted(os.listdir(self.tdir))

    def restore_jobs(self):
        return self.db.execute("SELECT * FROM jobs WHERE kind = 'restore' ORDER BY id").fetchall()

    def refused(self, r, status, code):
        assert r.status_code == status, r.text
        assert r.json()["error"]["code"] == code, r.text
        assert self.tickets() == [] and self.restore_jobs() == []

    def leaks(self, text: str) -> bool:
        return any(x in text for x in (CANARY, FRAGMENT, b64(CANARY), b64(CANARY)[8:28]))


@pytest.fixture
def rs(api_env, tmp_path, monkeypatch):
    return Restore(api_env, tmp_path, monkeypatch)


# ---- success ----------------------------------------------------------------------------------

def test_owner_restore_writes_the_ticket_and_creates_the_restore_job(rs):
    r = rs.post()
    assert r.status_code == 202, r.text
    assert list(r.json()) == ["job_id"]
    job = models.job_by_id(rs.db, r.json()["job_id"])
    assert (job["kind"], job["state"], job["reservation_id"], job["snapshot_id"]) == \
        ("restore", "pending", rs.rid, rs.sid)
    names = rs.tickets()
    assert len(names) == 1 and names[0].endswith(f"-{rs.w.uid}-{rs.pid}")
    assert (rs.tdir / names[0]).read_bytes() == CANARY.encode("ascii")
    assert rs.swap_calls                              # the swap was checked
    assert len(rs.recipient_calls) == 1               # S was checked against hdr.json once


def test_an_s_with_its_trailing_newline_is_accepted(rs):
    r = rs.post({"public_id": rs.pid, "s_b64": b64(CANARY + "\n")})
    assert r.status_code == 202, r.text
    assert (rs.tdir / rs.tickets()[0]).read_bytes() == CANARY.encode("ascii")


def test_the_reservation_and_snapshot_rows_are_not_changed(rs):
    before_res = dict(models.reservation_by_id(rs.db, rs.rid))
    before_snap = dict(rs.db.execute("SELECT * FROM snapshots WHERE id=?", (rs.sid,)).fetchone())
    assert rs.post().status_code == 202
    assert dict(models.reservation_by_id(rs.db, rs.rid)) == before_res
    assert dict(rs.db.execute("SELECT * FROM snapshots WHERE id=?", (rs.sid,)).fetchone()) \
        == before_snap


# ---- auth matrix ------------------------------------------------------------------------------

def test_no_token_is_401(rs):
    r = rs.c.post(f"/reservations/{rs.rid}/restore", json={"public_id": rs.pid, "s_b64": b64(CANARY)})
    rs.refused(r, 401, "unauthorized")


def test_another_user_is_refused(rs):
    rs.refused(rs.post(token=rs.env.tokens["bob"]), 403, "forbidden")


def test_an_admin_is_refused_on_another_users_reservation(rs):
    rs.refused(rs.post(token=rs.env.admin_token), 403, "forbidden")


def test_an_unknown_reservation_is_404(rs):
    rs.refused(rs.post(rid=999999), 404, "not_found")


def test_another_users_snapshot_is_not_found_on_your_own_reservation(rs):
    bob = World(rs.db, rs.w.root, state="active", owner="bob")
    rs.refused(rs.post(token=rs.env.tokens["bob"], rid=bob.rid), 404, "not_found")


def test_an_unknown_snapshot_is_404(rs):
    rs.refused(rs.post({"public_id": "f" * 32, "s_b64": b64(CANARY)}), 404, "not_found")


# ---- state checks -----------------------------------------------------------------------------

@pytest.mark.parametrize("state", ["queued", "provisioning", "ready", "cleaning", "released"])
def test_the_reservation_must_be_active(rs, state):
    rs.db.execute("UPDATE reservations SET state = ? WHERE id = ?", (state, rs.rid))
    rs.refused(rs.post(), 409, "invalid_state")


@pytest.mark.parametrize("state", ["capturing", "failed"])
def test_the_snapshot_must_be_saved(rs, state):
    rs.db.execute("UPDATE snapshots SET state = ? WHERE id = ?", (state, rs.sid))
    rs.refused(rs.post(), 409, "snapshot_not_saved")


def test_a_held_snapshot_is_refused(rs):
    _sid, pid = rs.saved("2026-11-21T08:00:00Z", held=True)
    rs.refused(rs.post({"public_id": pid, "s_b64": b64(CANARY)}), 409, "snapshot_held")


def test_a_snapshot_of_another_setup_is_refused(rs):
    other = mk_setup(rs.db, "tb-other", ["wire"], dpu_hw_class="c")
    _sid, pid = rs.saved("2026-11-22T08:00:00Z", setup_id=other)
    rs.refused(rs.post({"public_id": pid, "s_b64": b64(CANARY)}), 409, "snapshot_wrong_setup")


def test_a_setup_with_snapshots_off_is_refused(rs):
    rs.db.execute("UPDATE setups SET snapshot_enabled = 0 WHERE id = ?", (rs.w.sid,))
    rs.refused(rs.post(), 409, "snapshots_disabled")
    assert rs.recipient_calls == []


def _job(rs, res_id, kind, state):
    jid = models.create_job(rs.db, res_id, kind)
    rs.db.execute("UPDATE jobs SET state = ? WHERE id = ?", (state, jid))
    return jid


@pytest.mark.parametrize("kind", ["deploy", "cleanup", "reconcile", "restore"])
@pytest.mark.parametrize("state", ["running", "pending"])
def test_a_mutating_job_on_the_setup_is_busy(rs, kind, state):
    jid = _job(rs, rs.rid, kind, state)
    r = rs.post()
    assert r.status_code == 409 and r.json()["error"]["code"] == "busy", r.text
    assert rs.tickets() == []
    assert [j["id"] for j in rs.restore_jobs()] == ([jid] if kind == "restore" else [])


def test_a_mutating_job_of_another_reservation_on_the_setup_is_busy(rs):
    other = World(rs.db, rs.w.root, state="cleaning", owner="bob")
    _job(rs, other.rid, "cleanup", "running")
    rs.refused(rs.post(), 409, "busy")


@pytest.mark.parametrize("state", ["running", "pending", "succeeded", "failed"])
def test_a_health_probe_or_a_finished_job_is_not_busy(rs, state):
    _job(rs, rs.rid, "health_probe", state)
    _job(rs, rs.rid, "deploy", "succeeded")
    _job(rs, rs.rid, "restore", "failed")
    assert rs.post().status_code == 202


def test_a_second_restore_while_the_first_is_pending_is_busy_and_writes_no_second_ticket(rs):
    assert rs.post().status_code == 202
    r = rs.post()
    assert r.status_code == 409 and r.json()["error"]["code"] == "busy"
    assert len(rs.tickets()) == 1 and len(rs.restore_jobs()) == 1


def test_an_unsafe_swap_is_refused_before_s_is_looked_at(rs):
    rs.swap_ok = False
    rs.refused(rs.post(), 503, "swap_unsafe")
    assert rs.recipient_calls == []


# ---- S checks ---------------------------------------------------------------------------------

def test_a_wrong_key_is_422_and_no_ticket_exists(rs):
    rs.refused(rs.post({"public_id": rs.pid, "s_b64": b64(OTHER_S)}), 422, "snapshot_key_mismatch")
    assert len(rs.recipient_calls) == 1


def test_a_bad_hdr_json_is_refused_before_any_ticket(rs):
    from service import snapshots
    with open(snapshots.paths(rs.w.root, rs.w.uid, rs.pid)["hdr"], "w") as fh:
        fh.write("not json")
    rs.refused(rs.post(), 409, "snapshot_bad_header")


def test_a_missing_hdr_json_is_refused_before_any_ticket(rs):
    from service import snapshots
    os.unlink(snapshots.paths(rs.w.root, rs.w.uid, rs.pid)["hdr"])
    rs.refused(rs.post(), 404, "not_found")


def test_an_age_failure_is_refused_with_its_fixed_code(rs, monkeypatch):
    def broken(identity):
        raise agecli.AgeError(agecli.RECIPIENT_FAILED, 1)
    monkeypatch.setattr(agecli, "recipient_of", broken)
    r = rs.post()
    rs.refused(r, 503, "age_unavailable")
    assert agecli.RECIPIENT_FAILED in r.json()["error"]["message"]


def test_a_ticket_failure_leaves_no_job(rs):
    os.chmod(rs.tdir, 0o755)                          # not 0700: tickets.write refuses
    r = rs.post()
    os.chmod(rs.tdir, 0o700)
    rs.refused(r, 503, "ticket_unavailable")
    assert "ticket:invalid" in r.json()["error"]["message"]


@pytest.mark.parametrize("body", [
    {},                                                        # aba.py's preflight
    {"public_id": "f" * 32},
    {"s_b64": "eA=="},
    {"public_id": "f" * 32, "s_b64": "eA==", "save_snapshot": True},
])
def test_a_malformed_body_is_422(rs, body):
    r = rs.post(body)
    rs.refused(r, 422, "validation_error")


def test_an_empty_body_on_an_unknown_reservation_is_422_for_aba(rs):
    r = rs.c.post("/reservations/0/restore", headers=auth(rs.env.user_token), json={})
    assert r.status_code == 422


# ---- canary: S never leaves the request except into the ticket --------------------------------

MALFORMED = [
    lambda: CANARY,                                   # S itself, not base64 ("-" is not b64)
    lambda: b64(CANARY) + "!!",                       # base64 with junk
    lambda: b64(CANARY)[:-4],                         # cut short
    lambda: b64(CANARY.lower()),                      # decodes, but not an identity
    lambda: b64(CANARY + CANARY),                     # two of them
    lambda: b64(CANARY + "\n\n"),                     # more than one newline
    lambda: b64("x" + CANARY),
    lambda: base64.b64encode(b"\xff" + CANARY.encode()).decode(),   # not ASCII
    lambda: [CANARY],                                 # not a string
    lambda: {"s": CANARY},
    lambda: b64(CANARY) * 50,                         # long
]


@pytest.mark.parametrize("make", MALFORMED, ids=range(len(MALFORMED)))
def test_a_malformed_s_b64_is_422_and_never_echoed_or_logged(rs, make, caplog):
    caplog.set_level(logging.DEBUG)
    r = rs.post({"public_id": rs.pid, "s_b64": make()})
    rs.refused(r, 422, "validation_error")
    assert not rs.leaks(r.text)
    assert not rs.leaks(caplog.text)
    assert not any(rs.leaks(repr(rec.args)) for rec in caplog.records)
    assert rs.recipient_calls == []


def _all_text(rs):
    return "\n".join(rs.db.iterdump())             # the DB dump


def _files_but_tickets(rs):
    found = []
    for dirpath, _dirs, names in os.walk(rs.tmp):
        if os.path.abspath(dirpath) == os.path.abspath(rs.tdir):
            continue
        for n in names:
            p = os.path.join(dirpath, n)
            try:
                with open(p, "rb") as fh:
                    data = fh.read()
            except OSError:
                continue
            if CANARY.encode() in data or FRAGMENT.encode() in data \
                    or b64(CANARY).encode() in data:
                found.append(os.path.relpath(p, rs.tmp))
    return found


@pytest.mark.parametrize("case", ["ok", "mismatch", "busy", "swap", "not_active"])
def test_canary_s_is_never_in_the_db_logs_responses_or_other_files(rs, case, caplog):
    caplog.set_level(logging.DEBUG)
    s = OTHER_S if case == "mismatch" else CANARY
    if case == "busy":
        _job(rs, rs.rid, "deploy", "running")
    if case == "swap":
        rs.swap_ok = False
    if case == "not_active":
        rs.db.execute("UPDATE reservations SET state = 'ready' WHERE id = ?", (rs.rid,))
    r = rs.post({"public_id": rs.pid, "s_b64": b64(s)})
    for text in (r.text, _all_text(rs), caplog.text,
                 "\n".join(repr(rec.args) for rec in caplog.records)):
        assert not rs.leaks(text)
        assert OTHER_S not in text and OTHER_S[16:30] not in text
    assert _files_but_tickets(rs) == []
    if case == "ok":
        assert r.status_code == 202
        job = rs.c.get(f"/jobs/{r.json()['job_id']}", headers=auth(rs.env.user_token))
        assert job.status_code == 200 and not rs.leaks(job.text)
        assert not rs.leaks(rs.c.get(f"/reservations/{rs.rid}/jobs",
                                     headers=auth(rs.env.user_token)).text)
    else:
        assert rs.tickets() == []
