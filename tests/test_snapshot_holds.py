"""B-108a: snapshot holds, due deletions, delete lifecycle."""
import json
import os

import pytest

from service import models, snapshots, snapshot_holds
from tests.conftest import NOW
from tests.test_snapshots import World, saved_row, snap_settings


@pytest.fixture
def world(db, snap_settings, monkeypatch):
    if not hasattr(os, "geteuid"):
        monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    return World(db, snap_settings.snapshot_root)


def test_place_own_hold_sets_24h_and_owner(db, world):
    sid, pid = saved_row(world, "2026-11-20T08:00:00Z")
    row = db.execute("SELECT * FROM snapshots WHERE id = ?", (sid,)).fetchone()
    now = "2026-11-21T00:00:00Z"
    snapshot_holds.place_own_hold(db, row, world.uid, now)
    got = db.execute("SELECT * FROM snapshots WHERE id = ?", (sid,)).fetchone()
    assert got["delete_after"] == "2026-11-22T00:00:00Z"
    assert got["delete_requested_by"] == world.uid
    assert got["hold_approval_id"] is None


def test_clear_own_hold_clears_only_own_hold(db, world):
    sid, pid = saved_row(world, "2026-11-20T08:00:00Z", held=True)
    row = db.execute("SELECT * FROM snapshots WHERE id = ?", (sid,)).fetchone()
    snapshot_holds.clear_own_hold(db, row)
    got = db.execute("SELECT * FROM snapshots WHERE id = ?", (sid,)).fetchone()
    assert got["delete_after"] is None
    assert got["delete_requested_by"] is None
    assert got["hold_approval_id"] is None


def test_due_deletions_returns_own_due_and_failed_ignores_approval(db, world):
    due_id, _ = saved_row(world, "2026-11-20T08:00:00Z", held=True)
    db.execute("UPDATE snapshots SET delete_after = ? WHERE id = ?", ("2026-11-23T07:59:59Z", due_id))
    # approval-held: not due by this function
    appr_id, _ = saved_row(world, "2026-11-20T09:00:00Z")
    db.execute(
        "INSERT INTO admin_approvals(action,target_ref,requested_by,decided_by,state,decided_at,created_at,updated_at) VALUES ('lost_key_reset','key:1',?,?, 'approved',?,?,?)",
        (world.admin, world.uid, NOW.strftime('%Y-%m-%dT%H:%M:%SZ'), NOW.strftime('%Y-%m-%dT%H:%M:%SZ'), NOW.strftime('%Y-%m-%dT%H:%M:%SZ')))
    approval_id = db.execute("SELECT id FROM admin_approvals ORDER BY id DESC LIMIT 1").fetchone()[0]
    db.execute(
        "UPDATE snapshots SET delete_after=?, delete_requested_by=?, hold_approval_id=? WHERE id=?",
        ("2026-11-23T07:59:59Z", world.admin, approval_id, appr_id))
    # failed row returned immediately
    failed_id, _ = saved_row(world, "2026-11-20T10:00:00Z", state="failed")
    db.execute("UPDATE snapshots SET delete_after=NULL, hold_approval_id=NULL WHERE id=?", (failed_id,))
    rows = snapshot_holds.due_deletions(db, "2026-11-23T08:00:00Z")
    ids = {r["id"] for r in rows}
    assert due_id in ids
    assert failed_id in ids
    assert appr_id not in ids


def test_delete_snapshot_removes_files_then_row_and_audits(db, world, snap_settings):
    sid, pid = saved_row(world, "2026-11-20T08:00:00Z")
    row = db.execute("SELECT * FROM snapshots WHERE id = ?", (sid,)).fetchone()
    paths = snapshots.paths(snap_settings.snapshot_root, world.uid, pid)
    for p in paths.values():
        assert os.path.exists(p)
    snapshot_holds.delete_snapshot(db, row)
    for p in paths.values():
        assert not os.path.exists(p)
    assert db.execute("SELECT 1 FROM snapshots WHERE id = ?", (sid,)).fetchone() is None
    audit = db.execute("SELECT * FROM audit_events WHERE action='snapshot_delete'").fetchone()
    assert audit is not None
    detail = __import__('json').loads(audit["detail"])
    assert detail["public_id"] == pid
