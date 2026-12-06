import base64
import os
import dataclasses

from service import agecli, challenges, config, keys, models, snapshots

CREATED = "2026-09-01T09:00:00Z"
SOON = "2026-09-01T09:01:00Z"
AFTER = "2026-09-02T09:00:00Z"
NONCE = b"NONCE-CANARY-" + bytes(range(19))


def h(token):
    return {"Authorization": f"Bearer {token}"}


def uid(conn, name):
    return conn.execute("SELECT id FROM users WHERE username=?", (name,)).fetchone()[0]


def admin(conn, name="dev-admin"):
    return conn.execute("SELECT * FROM users WHERE username=?", (name,)).fetchone()


def recipient(tag="q"):
    return "age1" + tag * 58


def fake_age(monkeypatch):
    monkeypatch.setattr(agecli, "version", lambda: "v1.1.1")
    monkeypatch.setattr(agecli, "encrypt_to", lambda to, data: b"sealed:" + to.encode() + b":" + data)
    monkeypatch.setattr(challenges.secrets, "token_bytes", lambda n: NONCE)
    monkeypatch.setattr(models, "utcnow", lambda: SOON)


def active_key(conn, name, tag):
    kid = keys.enroll(conn, uid(conn, name), recipient(tag))
    keys.activate(conn, kid, admin(conn))
    return kid


def mk_snapshot(conn, root, owner, setup, key_id, public_id, key_bytes=b"old-key-age"):
    models.insert(conn, "snapshots", {
        "public_id": public_id, "user_id": owner, "setup_id": setup, "key_id": key_id,
        "state": "saved", "created_at": CREATED, "updated_at": CREATED})
    os.makedirs(snapshots.user_dir(root, owner), exist_ok=True)
    p = snapshots.paths(root, owner, public_id)
    for k, data in (("age", b"payload"), ("hdr", b"{}"), ("key", key_bytes)):
        with open(p[k], "wb") as fh:
            fh.write(data)
    return p


def issue_rotate(conn, name, fp):
    return challenges.issue(conn, conn.execute("SELECT * FROM users WHERE username=?", (name,)).fetchone(), "rotate", fp, CREATED)


def consume(conn, challenge_id, name, fp):
    conn.execute("BEGIN IMMEDIATE")
    try:
        challenges.consume(conn, challenge_id, conn.execute("SELECT * FROM users WHERE username=?", (name,)).fetchone(), "rotate", fp, NONCE, SOON)
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def setup_rotation(env, monkeypatch):
    fake_age(monkeypatch)
    c = env.client
    alice = uid(env.conn, "alice")
    setup = env.conn.execute("SELECT id FROM setups WHERE name='tb-01'").fetchone()[0]
    old = active_key(env.conn, "alice", "q")
    new = keys.enroll(env.conn, alice, recipient("p"))
    fp = env.conn.execute("SELECT fingerprint FROM keys WHERE id=?", (new,)).fetchone()[0]
    ch = issue_rotate(env.conn, "alice", fp)
    consume(env.conn, ch["challenge_id"], "alice", fp)
    return c, alice, setup, old, new, fp


def test_rotation_activate_retires_old_key(api_env, monkeypatch):
    c, alice, _setup, old, new, _fp = setup_rotation(api_env, monkeypatch)
    r = c.post(f"/admin/keys/{new}/activate", headers=h(api_env.admin_token))
    assert r.status_code == 200
    assert r.json()["state"] == "active"
    rows = api_env.conn.execute("SELECT id,state FROM keys WHERE user_id=? ORDER BY id", (alice,)).fetchall()
    assert [(r["id"], r["state"]) for r in rows] == [(old, "retired"), (new, "active")]


def test_rotation_refused_when_reset_open(api_env, monkeypatch):
    fake_age(monkeypatch)
    c = api_env.client
    alice = uid(api_env.conn, "alice")
    old = active_key(api_env.conn, "alice", "q")
    req = c.post("/admin/approvals", headers=h(api_env.admin_token), json={"action":"lost_key_reset","target_ref":f"key:{old}"})
    assert req.status_code == 201
    new = keys.enroll(api_env.conn, alice, recipient("p"))
    fp = api_env.conn.execute("SELECT fingerprint FROM keys WHERE id=?", (new,)).fetchone()[0]
    ch = issue_rotate(api_env.conn, "alice", fp)
    consume(api_env.conn, ch["challenge_id"], "alice", fp)
    r = c.post(f"/admin/keys/{new}/activate", headers=h(api_env.admin_token))
    assert r.status_code == 409
    assert api_env.conn.execute("SELECT state FROM keys WHERE id=?", (old,)).fetchone()[0] == "active"
    assert api_env.conn.execute("SELECT state FROM keys WHERE id=?", (new,)).fetchone()[0] == "pending"


def test_rotation_keyage_rewrap_and_status(api_env, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "settings", dataclasses.replace(config.settings, snapshot_root=str(tmp_path / "snapshots")))
    c, alice, setup, old, new, _fp = setup_rotation(api_env, monkeypatch)
    assert c.post(f"/admin/keys/{new}/activate", headers=h(api_env.admin_token)).status_code == 200
    p = mk_snapshot(api_env.conn, config.settings.snapshot_root, alice, setup, old, "a" * 32, b"old-key-age")

    status = c.get("/keys/rotation", headers=h(api_env.user_token))
    assert status.status_code == 200
    body = status.json()
    assert body["old_key_id"] == old
    assert body["new_key_id"] == new
    assert body["remaining"] == 1
    assert body["snapshot_ids"] == ["a" * 32]

    new_key_age = b"new-key-age-bytes"
    put = c.put(f"/snapshots/{'a'*32}/key.age", headers=h(api_env.user_token),
                json={"key_age_b64": base64.b64encode(new_key_age).decode(), "key_id": new})
    assert put.status_code == 200
    assert open(p["key"], "rb").read() == new_key_age
    row = api_env.conn.execute("SELECT key_id FROM snapshots WHERE public_id=?", ("a"*32,)).fetchone()
    assert row["key_id"] == new
    status2 = c.get("/keys/rotation", headers=h(api_env.user_token))
    assert status2.status_code == 200
    assert status2.json()["remaining"] == 0


def test_rotation_interrupted_rewrap_keeps_old_key_valid(api_env, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "settings", dataclasses.replace(config.settings, snapshot_root=str(tmp_path / "snapshots")))
    c, alice, setup, old, new, _fp = setup_rotation(api_env, monkeypatch)
    assert c.post(f"/admin/keys/{new}/activate", headers=h(api_env.admin_token)).status_code == 200
    p1 = mk_snapshot(api_env.conn, config.settings.snapshot_root, alice, setup, old, "a" * 32, b"old-key-age-1")
    p2 = mk_snapshot(api_env.conn, config.settings.snapshot_root, alice, setup, old, "b" * 32, b"old-key-age-2")

    put = c.put(f"/snapshots/{'a'*32}/key.age", headers=h(api_env.user_token),
                json={"key_age_b64": base64.b64encode(b"new-key-age-1").decode(), "key_id": new})
    assert put.status_code == 200

    status = c.get("/keys/rotation", headers=h(api_env.user_token)).json()
    assert status["remaining"] == 1
    assert status["snapshot_ids"] == ["b" * 32]
    assert open(p1["key"], "rb").read() == b"new-key-age-1"
    assert open(p2["key"], "rb").read() == b"old-key-age-2"
