"""B-108a: booking rules for snapshots."""
import dataclasses
import os

import pytest

from service import config, models
from tests.conftest import mk_setup, mk_usecase


def auth(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def api_world(api_env, tmp_path, monkeypatch):
    if not hasattr(os, "geteuid"):
        monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    root = str(tmp_path / "snaps")
    monkeypatch.setattr(config, "settings", dataclasses.replace(config.settings, snapshot_root=root))
    db = api_env.conn
    setup = db.execute("SELECT name FROM setups ORDER BY id LIMIT 1").fetchone()["name"]
    db.execute("UPDATE setups SET snapshot_enabled=0")
    db.execute("UPDATE setups SET snapshot_enabled=1 WHERE name=?", (setup,))
    return api_env, setup


def _uc(db):
    return db.execute("SELECT name FROM usecases WHERE yaml_path IS NOT NULL LIMIT 1").fetchone()[0]


def _active_key(db, env):
    uid = db.execute("SELECT id FROM users WHERE username='alice'").fetchone()[0]
    admin = db.execute("SELECT * FROM users WHERE username='dev-admin'").fetchone()
    kid = models.insert(db, "keys", {
        "user_id": uid, "recipient": "age1" + "q" * 58,
        "fingerprint": "0" * 64, "state": "active",
        "activated_at": models.utcnow(), "activated_by": admin["id"],
    })
    return kid


def test_booking_enabled_requires_active_key(api_world):
    api_env, _ = api_world
    r = api_env.client.post("/reservations", headers=auth(api_env.user_token), json={"usecase": _uc(api_env.conn), "hours": 1})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "snapshot_key_required"


def test_booking_rejects_save_snapshot_body(api_world):
    api_env, _ = api_world
    r = api_env.client.post("/reservations", headers=auth(api_env.user_token),
                            json={"usecase": _uc(api_env.conn), "hours": 1, "save_snapshot": True})
    assert r.status_code == 422


def test_booking_enabled_with_active_key_sets_save_snapshot(api_world):
    api_env, _ = api_world
    db = api_env.conn
    db.execute("UPDATE setups SET snapshot_enabled=1")
    _active_key(db, api_env)
    r = api_env.client.post("/reservations", headers=auth(api_env.user_token), json={"usecase": _uc(db), "hours": 1})
    assert r.status_code == 201, r.text
    rid = r.json()["id"]
    row = db.execute("SELECT save_snapshot FROM reservations WHERE id=?", (rid,)).fetchone()
    assert row["save_snapshot"] == 1


def test_booking_enabled_open_reset_refused(api_world):
    api_env, _ = api_world
    db = api_env.conn
    db.execute("UPDATE setups SET snapshot_enabled=1")
    kid = _active_key(db, api_env)
    req = api_env.client.post("/admin/approvals", headers=auth(api_env.admin_token),
                              json={"action": "lost_key_reset", "target_ref": f"key:{kid}"})
    assert req.status_code == 201
    r = api_env.client.post("/reservations", headers=auth(api_env.user_token), json={"usecase": _uc(db), "hours": 1})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "snapshot_reset_pending"


def test_booking_non_enabled_save_snapshot_zero(api_world):
    api_env, _ = api_world
    db = api_env.conn
    db.execute("UPDATE setups SET snapshot_enabled=0")
    r = api_env.client.post("/reservations", headers=auth(api_env.user_token), json={"usecase": _uc(db), "hours": 1})
    assert r.status_code == 201, r.text
    row = db.execute("SELECT save_snapshot FROM reservations WHERE id=?", (r.json()["id"],)).fetchone()
    assert row["save_snapshot"] == 0


def test_booking_snapshot_quota_refused(api_world, monkeypatch):
    api_env, _ = api_world
    db = api_env.conn
    db.execute("UPDATE setups SET snapshot_enabled=1")
    _active_key(db, api_env)
    monkeypatch.setattr(config, "settings", dataclasses.replace(config.settings, snapshot_quota_per_user=1))
    uid = db.execute("SELECT id FROM users WHERE username='alice'").fetchone()[0]
    setup_id = db.execute("SELECT id FROM setups LIMIT 1").fetchone()[0]
    models.insert(db, "snapshots", {
        "public_id": "0" * 32, "user_id": uid, "setup_id": setup_id, "key_id": 1,
        "state": "saved",
    })
    r = api_env.client.post("/reservations", headers=auth(api_env.user_token), json={"usecase": _uc(db), "hours": 1})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "snapshot_quota"


def test_admin_disable_refused_while_in_use(api_world):
    api_env, _ = api_world
    db = api_env.conn
    db.execute("UPDATE setups SET snapshot_enabled=1")
    _active_key(db, api_env)
    r = api_env.client.post("/reservations", headers=auth(api_env.user_token), json={"usecase": _uc(db), "hours": 1})
    assert r.status_code == 201
    setup = db.execute("SELECT name FROM setups WHERE snapshot_enabled=1 LIMIT 1").fetchone()["name"]
    d = api_env.client.post(f"/admin/setups/{setup}/snapshots", headers=auth(api_env.admin_token), json={"enabled": False})
    assert d.status_code == 409
    assert d.json()["error"]["code"] == "snapshots_in_use"
