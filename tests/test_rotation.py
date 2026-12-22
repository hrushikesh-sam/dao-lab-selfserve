import base64
import os
import dataclasses

import pytest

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

    new_key_age = b"age-encryption.org/v1\nnew-key-age-bytes"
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
                json={"key_age_b64": base64.b64encode(b"age-encryption.org/v1\nnew-key-age-1").decode(), "key_id": new})
    assert put.status_code == 200

    status = c.get("/keys/rotation", headers=h(api_env.user_token)).json()
    assert status["remaining"] == 1
    assert status["snapshot_ids"] == ["b" * 32]
    assert open(p1["key"], "rb").read() == b"age-encryption.org/v1\nnew-key-age-1"
    assert open(p2["key"], "rb").read() == b"old-key-age-2"


# ---- PR #37 review fixes (B-106b) ---------------------------------------------------------------

AGE_HDR = b"age-encryption.org/v1\n"
LATE = "2026-09-01T09:20:00Z"          # after the 10-minute TTL of a challenge issued at CREATED


def with_root(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "settings", dataclasses.replace(
        config.settings, snapshot_root=str(tmp_path / "snapshots")))
    return config.settings.snapshot_root


def fp_of(conn, key_id):
    return conn.execute("SELECT fingerprint FROM keys WHERE id=?", (key_id,)).fetchone()[0]


def key_states(conn, user_id):
    rows = conn.execute("SELECT id, state FROM keys WHERE user_id=? ORDER BY id", (user_id,))
    return [(r["id"], r["state"]) for r in rows]


def consume_at(conn, challenge_id, name, fp, now):
    conn.execute("BEGIN IMMEDIATE")
    try:
        challenges.consume(conn, challenge_id, conn.execute(
            "SELECT * FROM users WHERE username=?", (name,)).fetchone(), "rotate", fp, NONCE, now)
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def rotate_now(conn, name, tag):
    """One whole rotation for `name` through the services: enroll, confirm, activate."""
    new = keys.enroll(conn, uid(conn, name), recipient(tag))
    fp = fp_of(conn, new)
    consume(conn, issue_rotate(conn, name, fp)["challenge_id"], name, fp)
    keys.activate(conn, new, admin(conn))
    return new


def put_key_age(env, public_id, data, key_id):
    return env.client.put(f"/snapshots/{public_id}/key.age", headers=h(env.user_token),
                          json={"key_age_b64": base64.b64encode(data).decode(), "key_id": key_id})


def audits(conn, action):
    rows = conn.execute("SELECT object_type, object_id, detail FROM audit_events WHERE action=? ORDER BY id",
                        (action,)).fetchall()
    return [(r["object_type"], r["object_id"], models.from_json(r["detail"])) for r in rows]


def status_of(env):
    r = env.client.get("/keys/rotation", headers=h(env.user_token))
    assert r.status_code == 200
    return r.json()


# finding 1: --complete needs to know which key is active
def test_rotation_status_reports_the_active_fingerprint(api_env, monkeypatch):
    c, _alice, _setup, old, new, fp = setup_rotation(api_env, monkeypatch)
    before = status_of(api_env)
    assert before["active_fingerprint"] == fp_of(api_env.conn, old)
    assert before["old_key_id"] is None and before["remaining"] == 0
    assert c.post(f"/admin/keys/{new}/activate", headers=h(api_env.admin_token)).status_code == 200
    after = status_of(api_env)
    assert after["active_fingerprint"] == fp
    assert after["old_key_id"] == old and after["new_key_id"] == new


def test_rotation_status_without_an_active_key_has_no_fingerprint(api_env, monkeypatch):
    fake_age(monkeypatch)
    body = status_of(api_env)
    assert body["active_fingerprint"] is None and body["old_key_id"] is None
    assert body["remaining"] == 0 and body["capturing"] == 0 and body["snapshot_ids"] == []


# finding 2a: a late activation says why and how to retry
def test_activation_after_the_rotate_challenge_expired_is_refused_as_expired(api_env, monkeypatch):
    c, alice, _setup, old, new, fp = setup_rotation(api_env, monkeypatch)
    monkeypatch.setattr(models, "utcnow", lambda: LATE)
    r = c.post(f"/admin/keys/{new}/activate", headers=h(api_env.admin_token))
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "rotation_challenge_expired"
    assert "--confirm" in r.json()["error"]["message"]
    assert key_states(api_env.conn, alice) == [(old, "active"), (new, "pending")]
    # the user re-confirms with a fresh challenge; then the same activation works
    ch = challenges.issue(api_env.conn, admin(api_env.conn, "alice"), "rotate", fp, LATE)
    consume_at(api_env.conn, ch["challenge_id"], "alice", fp, LATE)
    r = c.post(f"/admin/keys/{new}/activate", headers=h(api_env.admin_token))
    assert r.status_code == 200
    assert key_states(api_env.conn, alice) == [(old, "retired"), (new, "active")]


def test_activation_without_any_rotate_challenge_still_reports_active_key_exists(api_env, monkeypatch):
    fake_age(monkeypatch)
    alice = uid(api_env.conn, "alice")
    old = active_key(api_env.conn, "alice", "q")
    new = keys.enroll(api_env.conn, alice, recipient("p"))
    r = api_env.client.post(f"/admin/keys/{new}/activate", headers=h(api_env.admin_token))
    assert r.status_code == 409 and r.json()["error"]["code"] == "active_key_exists"
    assert key_states(api_env.conn, alice) == [(old, "active"), (new, "pending")]


def test_an_open_unconsumed_rotate_challenge_is_not_an_expired_one(api_env, monkeypatch):
    fake_age(monkeypatch)
    alice = uid(api_env.conn, "alice")
    active_key(api_env.conn, "alice", "q")
    new = keys.enroll(api_env.conn, alice, recipient("p"))
    issue_rotate(api_env.conn, "alice", fp_of(api_env.conn, new))     # issued, never answered
    monkeypatch.setattr(models, "utcnow", lambda: LATE)
    r = api_env.client.post(f"/admin/keys/{new}/activate", headers=h(api_env.admin_token))
    assert r.status_code == 409 and r.json()["error"]["code"] == "active_key_exists"


# finding 3: no second rotation while snapshots remain on a retired key
@pytest.mark.parametrize("state", ["saved", "capturing"])
def test_second_rotation_refused_while_snapshots_remain_on_a_retired_key(api_env, monkeypatch, tmp_path, state):
    root = with_root(monkeypatch, tmp_path)
    c, alice, setup, old, new, _fp = setup_rotation(api_env, monkeypatch)
    assert c.post(f"/admin/keys/{new}/activate", headers=h(api_env.admin_token)).status_code == 200
    mk_snapshot(api_env.conn, root, alice, setup, old, "a" * 32)
    api_env.conn.execute("UPDATE snapshots SET state=? WHERE public_id=?", (state, "a" * 32))
    third = keys.enroll(api_env.conn, alice, recipient("z"))
    fp3 = fp_of(api_env.conn, third)
    consume(api_env.conn, issue_rotate(api_env.conn, "alice", fp3)["challenge_id"], "alice", fp3)
    r = c.post(f"/admin/keys/{third}/activate", headers=h(api_env.admin_token))
    assert r.status_code == 409 and r.json()["error"]["code"] == "rotation_incomplete"
    assert key_states(api_env.conn, alice) == [(old, "retired"), (new, "active"), (third, "pending")]


def test_second_rotation_allowed_once_the_first_is_complete(api_env, monkeypatch, tmp_path):
    root = with_root(monkeypatch, tmp_path)
    c, alice, setup, old, new, _fp = setup_rotation(api_env, monkeypatch)
    assert c.post(f"/admin/keys/{new}/activate", headers=h(api_env.admin_token)).status_code == 200
    mk_snapshot(api_env.conn, root, alice, setup, old, "a" * 32)
    assert put_key_age(api_env, "a" * 32, AGE_HDR + b"rewrapped", new).status_code == 200
    third = rotate_now(api_env.conn, "alice", "z")
    assert key_states(api_env.conn, alice) == [(old, "retired"), (new, "retired"), (third, "active")]


def test_rotation_status_counts_snapshots_on_every_retired_key(api_env, monkeypatch, tmp_path):
    root = with_root(monkeypatch, tmp_path)
    fake_age(monkeypatch)
    alice = uid(api_env.conn, "alice")
    setup = api_env.conn.execute("SELECT id FROM setups WHERE name='tb-01'").fetchone()[0]
    k1 = active_key(api_env.conn, "alice", "q")
    k2 = rotate_now(api_env.conn, "alice", "p")
    k3 = rotate_now(api_env.conn, "alice", "z")
    # rows left on two retired keys (a state the old code could reach)
    mk_snapshot(api_env.conn, root, alice, setup, k1, "a" * 32)
    mk_snapshot(api_env.conn, root, alice, setup, k2, "b" * 32)
    body = status_of(api_env)
    assert body["active_key_id"] == k3 and body["old_key_id"] == k2
    assert body["remaining"] == 2
    assert body["snapshot_ids"] == ["a" * 32, "b" * 32]


# finding 4: capturing rows are reported, never rewritten
def test_put_refuses_a_capturing_snapshot(api_env, monkeypatch, tmp_path):
    root = with_root(monkeypatch, tmp_path)
    c, alice, setup, old, new, _fp = setup_rotation(api_env, monkeypatch)
    assert c.post(f"/admin/keys/{new}/activate", headers=h(api_env.admin_token)).status_code == 200
    p = mk_snapshot(api_env.conn, root, alice, setup, old, "a" * 32, b"old-key-age")
    mk_snapshot(api_env.conn, root, alice, setup, old, "b" * 32)
    api_env.conn.execute("UPDATE snapshots SET state='capturing' WHERE public_id=?", ("a" * 32,))
    body = status_of(api_env)
    assert body["snapshot_ids"] == ["b" * 32]
    assert body["capturing"] == 1 and body["remaining"] == 2
    r = put_key_age(api_env, "a" * 32, AGE_HDR + b"rewrapped", new)
    assert r.status_code == 409 and r.json()["error"]["code"] == "snapshot_capturing"
    assert open(p["key"], "rb").read() == b"old-key-age"
    assert api_env.conn.execute("SELECT key_id FROM snapshots WHERE public_id=?", ("a" * 32,)).fetchone()[0] == old
    assert audits(api_env.conn, "snapshot_rewrap") == []


# finding 5: audit rows, ids only
def test_confirm_and_rewrap_write_audit_rows_with_ids_only(api_env, monkeypatch, tmp_path):
    root = with_root(monkeypatch, tmp_path)
    fake_age(monkeypatch)
    c = api_env.client
    alice = uid(api_env.conn, "alice")
    setup = api_env.conn.execute("SELECT id FROM setups WHERE name='tb-01'").fetchone()[0]
    old = active_key(api_env.conn, "alice", "q")
    new = keys.enroll(api_env.conn, alice, recipient("p"))
    fp = fp_of(api_env.conn, new)
    ch = issue_rotate(api_env.conn, "alice", fp)
    r = c.post("/keys/rotation/confirm", headers=h(api_env.user_token), json={
        "challenge_id": ch["challenge_id"], "nonce_b64": base64.b64encode(NONCE).decode(),
        "fingerprint": fp})
    assert r.status_code == 200
    assert audits(api_env.conn, "key_rotate_confirm") == [("key", new, {"key_id": new, "fingerprint": fp})]
    assert c.post(f"/admin/keys/{new}/activate", headers=h(api_env.admin_token)).status_code == 200
    mk_snapshot(api_env.conn, root, alice, setup, old, "a" * 32)
    assert put_key_age(api_env, "a" * 32, AGE_HDR + b"rewrapped", new).status_code == 200
    assert audits(api_env.conn, "snapshot_rewrap") == [
        ("snapshot", api_env.conn.execute("SELECT id FROM snapshots WHERE public_id=?", ("a" * 32,)).fetchone()[0],
         {"public_id": "a" * 32, "old_key_id": old, "new_key_id": new})]
    dump = "\n".join(api_env.conn.iterdump())
    assert NONCE.hex() not in dump and base64.b64encode(NONCE).decode() not in dump
    assert "AGE-SECRET-KEY" not in dump


def test_failed_confirm_writes_no_audit_row(api_env, monkeypatch):
    fake_age(monkeypatch)
    alice = uid(api_env.conn, "alice")
    active_key(api_env.conn, "alice", "q")
    new = keys.enroll(api_env.conn, alice, recipient("p"))
    fp = fp_of(api_env.conn, new)
    ch = issue_rotate(api_env.conn, "alice", fp)
    r = api_env.client.post("/keys/rotation/confirm", headers=h(api_env.user_token), json={
        "challenge_id": ch["challenge_id"], "nonce_b64": base64.b64encode(bytes(32)).decode(),
        "fingerprint": fp})
    assert r.status_code == 409
    assert audits(api_env.conn, "key_rotate_confirm") == []


# finding 6: the upload is checked and applied in one write transaction
def test_put_refuses_bytes_that_are_not_an_age_file(api_env, monkeypatch, tmp_path):
    root = with_root(monkeypatch, tmp_path)
    c, alice, setup, old, new, _fp = setup_rotation(api_env, monkeypatch)
    assert c.post(f"/admin/keys/{new}/activate", headers=h(api_env.admin_token)).status_code == 200
    p = mk_snapshot(api_env.conn, root, alice, setup, old, "a" * 32, b"old-key-age")
    bad = b"UPLOAD-CANARY-not-an-age-file"
    r = put_key_age(api_env, "a" * 32, bad, new)
    assert r.status_code == 422 and r.json()["error"]["code"] == "validation_error"
    assert b"UPLOAD-CANARY" not in r.content
    assert base64.b64encode(bad) not in r.content
    assert open(p["key"], "rb").read() == b"old-key-age"
    assert api_env.conn.execute("SELECT key_id FROM snapshots WHERE public_id=?", ("a" * 32,)).fetchone()[0] == old
    assert audits(api_env.conn, "snapshot_rewrap") == []


def test_put_answers_conflict_and_rolls_back_when_the_row_update_matches_nothing(api_env, monkeypatch, tmp_path):
    root = with_root(monkeypatch, tmp_path)
    c, alice, setup, old, new, _fp = setup_rotation(api_env, monkeypatch)
    assert c.post(f"/admin/keys/{new}/activate", headers=h(api_env.admin_token)).status_code == 200
    mk_snapshot(api_env.conn, root, alice, setup, old, "a" * 32)
    # the row changes under the request: the guarded UPDATE matches no row
    api_env.conn.execute("""CREATE TRIGGER test_skip_rewrap BEFORE UPDATE OF key_id ON snapshots
                            BEGIN SELECT RAISE(IGNORE); END""")
    r = put_key_age(api_env, "a" * 32, AGE_HDR + b"rewrapped", new)
    api_env.conn.execute("DROP TRIGGER test_skip_rewrap")
    assert r.status_code == 409 and r.json()["error"]["code"] == "conflict"
    assert api_env.conn.execute("SELECT key_id FROM snapshots WHERE public_id=?", ("a" * 32,)).fetchone()[0] == old
    assert audits(api_env.conn, "snapshot_rewrap") == []
    assert not api_env.conn.in_transaction


def test_put_leaves_no_temp_file_behind(api_env, monkeypatch, tmp_path):
    root = with_root(monkeypatch, tmp_path)
    c, alice, setup, old, new, _fp = setup_rotation(api_env, monkeypatch)
    assert c.post(f"/admin/keys/{new}/activate", headers=h(api_env.admin_token)).status_code == 200
    p = mk_snapshot(api_env.conn, root, alice, setup, old, "a" * 32)
    assert put_key_age(api_env, "a" * 32, AGE_HDR + b"rewrapped", new).status_code == 200
    names = sorted(os.listdir(os.path.dirname(p["key"])))
    assert names == sorted([".incoming"] + [os.path.basename(p[k]) for k in ("age", "hdr", "key")])
    assert os.stat(p["key"]).st_mode & 0o777 == 0o600


def test_rewrap_into_a_missing_user_directory_creates_it_0700(api_env, monkeypatch, tmp_path):
    """AUD-17: the rewrap makes the snapshot dirs through snapshots.ensure_dirs (0700)."""
    root = with_root(monkeypatch, tmp_path)
    c, alice, setup, old, new, _fp = setup_rotation(api_env, monkeypatch)
    assert c.post(f"/admin/keys/{new}/activate", headers=h(api_env.admin_token)).status_code == 200
    models.insert(api_env.conn, "snapshots", {
        "public_id": "c" * 32, "user_id": alice, "setup_id": setup, "key_id": old,
        "state": "saved", "created_at": CREATED, "updated_at": CREATED})
    assert not os.path.exists(root)
    assert put_key_age(api_env, "c" * 32, AGE_HDR + b"rewrapped", new).status_code == 200
    udir = snapshots.user_dir(root, alice)
    for d in (root, udir):
        assert os.lstat(d).st_mode & 0o777 == 0o700, d
    key = snapshots.paths(root, alice, "c" * 32)["key"]
    assert os.lstat(key).st_mode & 0o777 == 0o600
    assert open(key, "rb").read() == AGE_HDR + b"rewrapped"


def test_rewrap_refuses_a_symlinked_user_directory(api_env, monkeypatch, tmp_path):
    root = with_root(monkeypatch, tmp_path)
    c, alice, setup, old, new, _fp = setup_rotation(api_env, monkeypatch)
    assert c.post(f"/admin/keys/{new}/activate", headers=h(api_env.admin_token)).status_code == 200
    models.insert(api_env.conn, "snapshots", {
        "public_id": "d" * 32, "user_id": alice, "setup_id": setup, "key_id": old,
        "state": "saved", "created_at": CREATED, "updated_at": CREATED})
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    os.makedirs(root, mode=0o700)
    os.symlink(elsewhere, snapshots.user_dir(root, alice))
    r = put_key_age(api_env, "d" * 32, AGE_HDR + b"rewrapped", new)
    assert r.status_code == 500 and r.json()["error"]["code"] == "storage_unsafe"
    assert os.listdir(elsewhere) == []
    row = api_env.conn.execute("SELECT key_id FROM snapshots WHERE public_id=?", ("d" * 32,)).fetchone()
    assert row["key_id"] == old
