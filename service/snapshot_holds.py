"""B-108a: snapshot_holds.py."""
from __future__ import annotations

import sqlite3
from datetime import timedelta

from . import config, models, snapshots

HOLD_HOURS = 24
TS = "%Y-%m-%dT%H:%M:%SZ"


def _ts(now) -> str:
    if hasattr(now, "strftime"):
        return now.strftime(TS)
    return now


class SnapshotHoldError(ValueError):
    pass


def place_own_hold(conn: sqlite3.Connection, snap_row, requested_by: int, now=None) -> None:
    if snap_row["state"] != "saved":
        raise SnapshotHoldError("only saved snapshots can be held")
    now_s = _ts(now or models.utcnow())
    delete_after = (models.parse_ts(now_s) + timedelta(hours=HOLD_HOURS)).strftime(TS)
    cur = conn.execute(
        """UPDATE snapshots
           SET delete_after = ?, delete_requested_by = ?, hold_approval_id = NULL, updated_at = ?
           WHERE id = ? AND state = 'saved' AND hold_approval_id IS NULL""",
        (delete_after, requested_by, now_s, snap_row["id"]))
    if cur.rowcount != 1:
        raise SnapshotHoldError("snapshot cannot be held")


def clear_own_hold(conn: sqlite3.Connection, snap_row, now: str | None = None) -> None:
    now = now or models.utcnow()
    cur = conn.execute(
        """UPDATE snapshots
           SET delete_after = NULL, delete_requested_by = NULL, hold_approval_id = NULL, updated_at = ?
           WHERE id = ? AND hold_approval_id IS NULL""",
        (now, snap_row["id"]))
    if cur.rowcount != 1:
        raise SnapshotHoldError("snapshot hold cannot be cleared")


def due_deletions(conn: sqlite3.Connection, now: str) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT s.* FROM snapshots s
           LEFT JOIN reservations r ON r.id = s.reservation_id
           WHERE (s.state = 'failed' AND (
                    s.reservation_id IS NULL
                    OR r.id IS NULL
                    OR (r.state = 'released' AND NOT EXISTS (
                          SELECT 1 FROM jobs j
                          WHERE j.reservation_id = r.id AND j.state IN ('pending', 'running')))
                  ))
              OR (s.hold_approval_id IS NULL AND s.delete_after IS NOT NULL AND s.delete_after <= ?)
           ORDER BY s.id""", (now,)).fetchall()


def delete_snapshot(conn: sqlite3.Connection, snap_row) -> None:
    import os
    from . import config
    root = os.path.abspath(config.settings.snapshot_root)
    snapshots.delete_snapshot_files(root, snap_row["user_id"], snap_row["public_id"])
    conn.execute("DELETE FROM snapshots WHERE id = ?", (snap_row["id"],))
    models.audit(conn, "engine", "snapshot_delete", "snapshot", snap_row["id"],
                 {"snapshot_id": snap_row["id"], "public_id": snap_row["public_id"],
                  "user_id": snap_row["user_id"], "setup_id": snap_row["setup_id"],
                  "state": snap_row["state"]})
