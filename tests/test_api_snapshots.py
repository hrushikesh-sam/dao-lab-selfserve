"""B-108a: snapshot API routes."""
import base64
import dataclasses
import os

import pytest

from service import config, models
from tests.conftest import mk_user
from tests.test_snapshots import World, recipient, saved_row, snap_settings


def auth(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def world(db, snap_settings, monkeypatch):
    if not hasattr(os, "geteuid"):
        monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    return World(db, snap_settings.snapshot_root)


@pytest.fixture
def api_snap(api_env, tmp_path, monkeypatch):
    if not hasattr(os, "geteuid"):
        monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    root = str(tmp_path / "snaps")
    monkeypatch.setattr(config, "settings", dataclasses.replace(config.settings, snapshot_root=root))
    db = api_env.conn
    w = World(db, root)
    sid, pid = saved_row(w, "2026-11-20T08:00:00Z")
    return api_env, w, sid, pid


def _issue(client, token, purpose, target_ref):
    r = client.post("/challenges", headers=auth(token), json={"purpose": purpose, "target_ref": target_ref})
    assert r.status_code == 200, r.text
    return r.json()


def test_snapshot_list_and_downloads_owner_only(api_snap):
    api_env, w, sid, pid = api_snap
    c = api_env.client
    r = c.get("/snapshots", headers=auth(api_env.user_token))
    assert r.status_code == 200
    assert r.json()[0]["public_id"] == pid
    assert "path" not in str(r.json())
    for suffix in ("key.age", "hdr.json", "payload"):
        d = c.get(f"/snapshots/{pid}/{suffix}", headers=auth(api_env.user_token))
        assert d.status_code == 200
    r2 = c.get("/snapshots", headers=auth(api_env.tokens["bob"]))
    assert r2.status_code == 200 and r2.json() == []
    assert c.get(f"/snapshots/{pid}/key.age", headers=auth(api_env.tokens["bob"])).status_code == 404


def _active_key(db, username, fp_byte):
    uid = db.execute("SELECT id FROM users WHERE username=?", (username,)).fetchone()[0]
    admin = db.execute("SELECT * FROM users WHERE username='dev-admin'").fetchone()
    existing = db.execute("SELECT id FROM keys WHERE user_id=? AND state='active'", (uid,)).fetchone()
    if existing:
        return existing["id"]
    return models.insert(db, "keys", {
        "user_id": uid, "recipient": "age1" + "q" * 58,
        "fingerprint": fp_byte * 64, "state": "active",
        "activated_at": models.utcnow(), "activated_by": admin["id"],
    })


def test_snapshot_delete_and_cancel_require_owner_challenge(api_snap, monkeypatch):
    api_env, w, sid, pid = api_snap
    c = api_env.client
    from service import agecli, challenges
    monkeypatch.setattr(agecli, "version", lambda: None)
    monkeypatch.setattr(agecli, "encrypt_to", lambda recipient, data: b"cipher")
    monkeypatch.setattr(challenges, "consume", lambda *a, **k: None)
    _active_key(api_env.conn, "bob", "1")
    _active_key(api_env.conn, "alice", "2")
    # bob cannot act on alice snapshot (404, no existence leak)
    r = c.post(f"/snapshots/{pid}/delete", headers=auth(api_env.tokens["bob"]),
               json={"challenge_id": 999999, "nonce_b64": base64.b64encode(b"\x00"*32).decode()})
    assert r.status_code == 404

    ch = _issue(c, api_env.user_token, "delete", pid)
    r = c.post(f"/snapshots/{pid}/delete", headers=auth(api_env.user_token),
               json={"challenge_id": ch["challenge_id"], "nonce_b64": base64.b64encode(b"\x01"*32).decode()})
    assert r.status_code == 200, r.text
    assert r.json()["held_by"] == "own"

    ch2 = _issue(c, api_env.user_token, "cancel_delete", pid)
    r = c.post(f"/snapshots/{pid}/cancel-delete", headers=auth(api_env.user_token),
               json={"challenge_id": ch2["challenge_id"], "nonce_b64": base64.b64encode(b"\x02"*32).decode()})
    assert r.status_code == 200, r.text
    assert r.json()["held_by"] is None


def test_admin_snapshot_delete_places_hold(api_snap):
    api_env, w, sid, pid = api_snap
    c = api_env.client
    r = c.post(f"/admin/snapshots/{pid}/delete", headers=auth(api_env.admin_token))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["delete_after"] is not None
    assert body["held_by"] == "admin"


def test_snapshot_delete_hold_rejects_non_saved_state(api_snap, monkeypatch):
    api_env, w, sid, pid = api_snap
    c = api_env.client
    from service import agecli, challenges
    monkeypatch.setattr(agecli, "version", lambda: None)
    monkeypatch.setattr(agecli, "encrypt_to", lambda recipient, data: b"cipher")
    monkeypatch.setattr(challenges, "consume", lambda *a, **k: None)
    _active_key(api_env.conn, "alice", "2")
    ch = _issue(c, api_env.user_token, "delete", pid)
    api_env.conn.execute("UPDATE snapshots SET state='failed' WHERE public_id=?", (pid,))
    api_env.conn.commit()
    r = c.post(f"/snapshots/{pid}/delete", headers=auth(api_env.user_token),
               json={"challenge_id": ch["challenge_id"], "nonce_b64": base64.b64encode(b"\x01"*32).decode()})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "invalid_state"


def test_admin_snapshot_delete_rejects_non_saved_state(api_snap):
    api_env, w, sid, pid = api_snap
    c = api_env.client
    api_env.conn.execute("UPDATE snapshots SET state='failed' WHERE public_id=?", (pid,))
    api_env.conn.commit()
    r = c.post(f"/admin/snapshots/{pid}/delete", headers=auth(api_env.admin_token))
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "invalid_state"


def test_snapshot_endpoint_auth_matrix(api_snap):
    api_env, w, sid, pid = api_snap
    c = api_env.client
    # other user cannot read
    assert c.get(f"/snapshots/{pid}/key.age", headers=auth(api_env.tokens["bob"])).status_code == 404
    # admin can download (owner/admin path)
    assert c.get(f"/snapshots/{pid}/key.age", headers=auth(api_env.admin_token)).status_code == 200
    # admin hold requires admin
    assert c.post(f"/admin/snapshots/{pid}/delete", headers=auth(api_env.user_token)).status_code == 403
    assert c.post(f"/admin/snapshots/{pid}/delete", headers=auth(api_env.admin_token)).status_code == 200
