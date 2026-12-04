"""B-114-tools: the synthetic 30-user capacity test (errata E-15 §7), on the mock runner and a tmp
snapshot_root. No large file is made: the mock's sealed files are tiny and the free space is
patched.

Tested: headroom and retention, as they are today. NOT tested: the per-user and global quotas,
which are B-108a's and don't exist yet (the last test is skipped and says so).
"""
import os
import types

import pytest

from service import models, snapshots
from tests.test_engine_snapshot import Spy, audits, availability, res_state, tick
from tests.test_snapshots import (World, fake_age, files_under, saved_row,  # noqa: F401
                                  snap_settings)

USERS = 30


def save_once(db, root, n):
    """One reservation of user n on its own cleanup: the real engine, the mock runner."""
    w = World(db, root, owner=f"user{n:02d}")
    models.create_job(db, w.rid, "cleanup")
    tick(db, Spy(db, w.rid))
    return w


def saved(db, uid):
    return [r["public_id"] for r in db.execute(
        "SELECT public_id FROM snapshots WHERE user_id = ? AND state = 'saved' ORDER BY id",
        (uid,))]


def files_of(root, uid):
    return sorted(os.path.basename(f) for f in files_under(os.path.join(root, f"u{uid}")))


def expected_files(pids):
    return sorted(f"{p}{ext}" for p in pids for ext in (".age", ".key.age", ".hdr.json"))


def test_thirty_users_keep_their_three_newest_snapshots_and_no_one_else_s(db, snap_settings,
                                                                          fake_age):
    root = snap_settings.snapshot_root
    every = {}
    for _ in range(snapshots.KEEP + 1):
        for n in range(USERS):
            w = save_once(db, root, n)
            assert res_state(w) == "released"
            every.setdefault(w.uid, []).append(
                db.execute("SELECT public_id FROM snapshots WHERE reservation_id = ?",
                           (w.rid,)).fetchone()[0])
    assert len(every) == USERS
    for uid, pids in every.items():
        assert len(set(pids)) == snapshots.KEEP + 1
        assert saved(db, uid) == pids[1:]                          # only the oldest is gone
        assert files_of(root, uid) == expected_files(pids[1:])
    rows = db.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
    assert rows == USERS * snapshots.KEEP == 90


def test_a_held_snapshot_is_kept_and_not_counted(db, snap_settings, fake_age):
    root = snap_settings.snapshot_root
    worlds = [World(db, root, owner=f"user{n:02d}") for n in range(USERS)]
    held = [saved_row(w, "2026-01-01T00:00:00Z", held=True) for w in worlds]
    assert len(held) == USERS
    for w in worlds:                                # so these reservations have no cleanup job
        db.execute("UPDATE reservations SET state = 'released' WHERE id = ?", (w.rid,))
    for _ in range(snapshots.KEEP + 1):
        for n in range(USERS):
            save_once(db, root, n)
    for w in worlds:
        assert len(saved(db, w.uid)) == snapshots.KEEP + 1         # 3 + the held one (Q-16)


def test_low_space_refuses_the_capture_and_touches_no_saved_snapshot(db, snap_settings, fake_age,
                                                                     monkeypatch):
    root = snap_settings.snapshot_root
    for n in range(USERS):
        save_once(db, root, n)
    before = files_under(root)
    assert len(before) == USERS * 3
    need = 2 * snap_settings.snapshot_cap_bytes + snapshots.HEADROOM_MARGIN
    free = types.SimpleNamespace(free=need - 1)
    monkeypatch.setattr(snapshots.shutil, "disk_usage", lambda path: free)
    w = World(db, root, owner="user00")
    jid = models.create_job(db, w.rid, "cleanup")
    s = Spy(db, w.rid)
    tick(db, s)
    assert "capture" not in s.order and "wipe" not in s.order       # the home is kept
    assert (res_state(w), availability(w)) == ("quarantined", "quarantined")
    assert "home:lab" in models.job_by_id(db, jid)["error"]
    assert audits(db, "snapshot_capture")[-1]["reason"] == "storage_low"
    assert files_under(root) == before
    free.free = need                                                # exactly enough is enough
    assert snapshots.headroom_ok(root, snap_settings.snapshot_cap_bytes)


def test_quotas():
    pytest.skip("needs B-108a: the per-user and global snapshot quotas are not implemented yet")
