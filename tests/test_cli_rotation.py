"""B-106b: `daolab key rotate`, `--confirm` and `--complete`, end to end with the REAL age.

The CLI's `_api` is routed to the FastAPI TestClient (the real API over a temp DB), so every
check the API makes runs. age and age-keygen are the pinned v1.1.1 binaries (requires_age); their
subprocess calls are recorded (argv and env, never stdin) for the canary. Identity files live
under tmp_path, never in ~/.config/daolab. The identities and every S are generated at runtime and
compared only through sha256 digests and counts, so a failing assertion can't print one.
"""
import base64
import dataclasses
import hashlib
import json
import logging
import os
import sys
from datetime import timedelta

import pytest

from service import agecli, cli, config, keys, models, snapshots

pytestmark = pytest.mark.requires_age


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def h(token):
    return {"Authorization": f"Bearer {token}"}


class Rig:
    """alice with an active key (the OLD identity on disk), n saved snapshots sealed to it."""

    def __init__(self, env, tmp_path, monkeypatch, caplog):
        self.env, self.tmp, self.mp = env, tmp_path, monkeypatch
        self.conn = env.conn
        keydir = tmp_path / "keys"
        keydir.mkdir(mode=0o700)
        self.identity = str(keydir / "identity.txt")
        self.new = self.identity + ".new"
        self.retired = self.identity + ".retired"
        self.tempdir = tmp_path / "tmp"
        self.tempdir.mkdir()
        monkeypatch.setattr("tempfile.tempdir", str(self.tempdir))
        monkeypatch.setattr(config, "settings", dataclasses.replace(
            config.settings, identity_file=self.identity, snapshot_root=str(tmp_path / "snapshots"),
            api_url="http://api.invalid", token="unused"))
        self.calls, self.responses = [], []
        self.puts, self.stop_after_puts = 0, None
        real_run = agecli.subprocess.run

        def run(argv, **kw):
            self.calls.append({"argv": list(argv), "env": kw.get("env")})
            return real_run(argv, **kw)

        monkeypatch.setattr(agecli.subprocess, "run", run)
        monkeypatch.setattr(cli, "_api", self.api)
        caplog.set_level(logging.DEBUG)
        self.caplog = caplog

        self.alice = self.conn.execute("SELECT id FROM users WHERE username='alice'").fetchone()[0]
        self.setup = self.conn.execute("SELECT id FROM setups WHERE name='tb-01'").fetchone()[0]
        old_identity, old_recipient = agecli.keygen()
        fd = os.open(self.identity, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(old_identity)
        self.secrets = [old_identity]
        self.old_sha = sha(old_identity)
        self.old_key = keys.enroll(self.conn, self.alice, old_recipient)
        r = env.client.post(f"/admin/keys/{self.old_key}/activate", headers=h(env.admin_token))
        assert r.status_code == 200
        self.old_recipient = old_recipient
        self.s_sha = {}

    # -- the API, through the TestClient ----------------------------------------------------
    def api(self, method, path, body=None, raw=False):
        if method == "PUT":
            if self.stop_after_puts is not None and self.puts >= self.stop_after_puts:
                cli._die("api unreachable at http://api.invalid: interrupted")
            self.puts += 1
        r = self.env.client.request(method, path, headers=h(self.env.user_token), json=body)
        self.responses.append(r.content)
        if r.status_code >= 400:
            err = r.json()["error"]
            cli._die(f"{err['code']}: {err['message']}")
        return r.content if raw else r.json()

    def admin_activate(self, key_id):
        r = self.env.client.post(f"/admin/keys/{key_id}/activate", headers=h(self.env.admin_token))
        self.responses.append(r.content)
        return r

    def rotate(self, *flags):
        self.mp.setattr(sys, "argv", ["daolab", "key", "rotate", *flags])
        with pytest.raises(SystemExit) as exc:
            cli.main()
        return exc.value.code

    # -- snapshots --------------------------------------------------------------------------
    def snapshot(self, public_id, state="saved", key_id=None, recipient=None):
        s, _s_recipient = agecli.keygen()            # S: an age identity, as the engine makes it
        self.secrets.append(s)
        self.s_sha[public_id] = sha(s)
        models.insert(self.conn, "snapshots", {
            "public_id": public_id, "user_id": self.alice, "setup_id": self.setup,
            "key_id": key_id or self.old_key, "state": state,
            "created_at": "2026-09-01T09:00:00Z", "updated_at": "2026-09-01T09:00:00Z"})
        os.makedirs(snapshots.user_dir(config.settings.snapshot_root, self.alice), exist_ok=True)
        p = snapshots.paths(config.settings.snapshot_root, self.alice, public_id)
        with open(p["key"], "wb") as fh:
            fh.write(agecli.encrypt_to(recipient or self.old_recipient, s))
        for k, data in (("age", b"payload"), ("hdr", b"{}")):
            with open(p[k], "wb") as fh:
                fh.write(data)
        return p

    def key_path(self, public_id):
        return snapshots.paths(config.settings.snapshot_root, self.alice, public_id)["key"]

    def unwrap_sha(self, identity_path, public_id):
        """sha256 of S as `identity_path` unwraps it from key.age, or 'fail'."""
        with open(identity_path, "rb") as fh:
            identity = fh.read()
        try:
            return sha(agecli.decrypt_file(identity, self.key_path(public_id)))
        except agecli.AgeError:
            return "fail"

    def row_key(self, public_id):
        return self.conn.execute("SELECT key_id FROM snapshots WHERE public_id=?",
                                 (public_id,)).fetchone()[0]

    def file_sha(self, path):
        with open(path, "rb") as fh:
            return sha(fh.read())

    def pending_key(self):
        return self.conn.execute(
            "SELECT id FROM keys WHERE user_id=? AND state='pending'", (self.alice,)).fetchone()[0]

    def key_states(self):
        return [r["state"] for r in self.conn.execute(
            "SELECT state FROM keys WHERE user_id=? ORDER BY id", (self.alice,))]

    def remember_new_identity(self):
        with open(self.new, "rb") as fh:
            ident = fh.read()
        self.secrets.append(ident)
        self.new_sha = sha(ident)

    # -- canary -----------------------------------------------------------------------------
    def leak_count(self, capsys) -> int:
        out = capsys.readouterr()
        texts = [out.out.encode(), out.err.encode(), self.caplog.text.encode(),
                 "\n".join(self.conn.iterdump()).encode(),
                 json.dumps([c["argv"] for c in self.calls]).encode(),
                 json.dumps([c["env"] for c in self.calls]).encode(), *self.responses]
        needles = []
        for secret in self.secrets:
            text = secret.strip()
            needles += [text, text[16:40], base64.b64encode(text), text.lower()]
        return sum(1 for t in texts for n in needles if n in t)


PIDS = [c * 32 for c in "abc"]


@pytest.fixture
def rig(api_env, tmp_path, monkeypatch, caplog):
    return Rig(api_env, tmp_path, monkeypatch, caplog)


def start_and_activate(rig):
    assert rig.rotate() == 0
    rig.remember_new_identity()
    new = rig.pending_key()
    assert rig.admin_activate(new).status_code == 200         # dev-admin, not alice
    return new


def test_full_rotation_interrupted_then_retried(rig, capsys):
    for pid in PIDS:
        rig.snapshot(pid)
    new = start_and_activate(rig)
    assert rig.key_states() == ["retired", "active"]

    rig.stop_after_puts = 1                                   # the link drops after 1 of 3 PUTs
    assert rig.rotate("--complete") == 1
    done, left = PIDS[:1], PIDS[1:]
    assert [rig.row_key(p) for p in PIDS] == [new, rig.old_key, rig.old_key]
    assert [rig.unwrap_sha(rig.new, p) for p in done] == [rig.s_sha[p] for p in done]
    assert [rig.unwrap_sha(rig.identity, p) for p in left] == [rig.s_sha[p] for p in left]
    assert rig.file_sha(rig.identity) == rig.old_sha and rig.file_sha(rig.new) == rig.new_sha
    assert not os.path.lexists(rig.retired)

    rig.stop_after_puts = None
    assert rig.rotate("--complete") == 0
    assert "rotation complete" in capsys.readouterr().out
    assert rig.file_sha(rig.identity) == rig.new_sha
    assert rig.file_sha(rig.retired) == rig.old_sha
    assert not os.path.lexists(rig.new)
    assert [rig.row_key(p) for p in PIDS] == [new] * 3
    assert [rig.unwrap_sha(rig.identity, p) for p in PIDS] == [rig.s_sha[p] for p in PIDS]
    assert [rig.unwrap_sha(rig.retired, p) for p in PIDS] == ["fail"] * 3
    assert os.listdir(rig.tempdir) == []
    assert rig.leak_count(capsys) == 0


def test_complete_before_activation_is_refused_and_touches_nothing(rig, capsys):
    rig.snapshot(PIDS[0])
    assert rig.rotate() == 0
    rig.remember_new_identity()
    key_before = rig.file_sha(rig.key_path(PIDS[0]))
    capsys.readouterr()
    assert rig.rotate("--complete") == 1
    err = capsys.readouterr().err
    assert "not active" in err
    assert rig.file_sha(rig.identity) == rig.old_sha and rig.file_sha(rig.new) == rig.new_sha
    assert not os.path.lexists(rig.retired)
    assert rig.file_sha(rig.key_path(PIDS[0])) == key_before
    assert rig.row_key(PIDS[0]) == rig.old_key and rig.puts == 0
    assert rig.key_states() == ["active", "pending"]
    assert rig.leak_count(capsys) == 0


def test_complete_before_activation_is_refused_on_a_second_rotation_too(rig, capsys):
    # after one finished rotation a retired key exists, so old_key_id alone proves nothing
    start_and_activate(rig)
    assert rig.rotate("--complete") == 0
    assert rig.rotate() == 0
    rig.remember_new_identity()
    current = rig.file_sha(rig.identity)
    capsys.readouterr()
    assert rig.rotate("--complete") == 1
    assert "not active" in capsys.readouterr().err
    assert rig.file_sha(rig.identity) == current and rig.file_sha(rig.new) == rig.new_sha
    assert rig.key_states() == ["retired", "active", "pending"]


def test_expired_challenge_then_confirm_then_activation_works(rig, capsys):
    rig.snapshot(PIDS[0])
    assert rig.rotate() == 0
    rig.remember_new_identity()
    new = rig.pending_key()
    late = models.format_ts(models.parse_ts(models.utcnow()) + timedelta(minutes=11))
    with pytest.MonkeyPatch.context() as clock:               # the admin acts 11 minutes later
        clock.setattr(models, "utcnow", lambda: late)
        r = rig.admin_activate(new)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "rotation_challenge_expired"
    assert rig.key_states() == ["active", "pending"]

    capsys.readouterr()
    assert rig.rotate() == 1                                  # plain rotate: .new already there
    assert "--confirm" in capsys.readouterr().err
    assert rig.file_sha(rig.new) == rig.new_sha

    assert rig.rotate("--confirm") == 0
    assert rig.admin_activate(new).status_code == 200
    assert rig.rotate("--complete") == 0
    assert rig.file_sha(rig.identity) == rig.new_sha
    assert rig.unwrap_sha(rig.identity, PIDS[0]) == rig.s_sha[PIDS[0]]
    confirms = rig.conn.execute(
        "SELECT COUNT(*) FROM audit_events WHERE action='key_rotate_confirm'").fetchone()[0]
    assert confirms == 2
    assert rig.leak_count(capsys) == 0


def test_confirm_without_a_new_identity_or_pending_key_is_refused(rig, capsys):
    assert rig.rotate("--confirm") == 1                       # no .new at all
    assert rig.rotate() == 0
    rig.remember_new_identity()
    rig.conn.execute("DELETE FROM keys WHERE user_id=? AND state='pending'", (rig.alice,))
    capsys.readouterr()
    assert rig.rotate("--confirm") == 1
    assert "pending" in capsys.readouterr().err
    assert rig.file_sha(rig.new) == rig.new_sha


def test_confirm_and_complete_cannot_be_combined(rig):
    assert rig.rotate("--confirm", "--complete") == 2

def test_complete_falls_back_when_retired_name_is_taken(rig, capsys, monkeypatch):
    rig.snapshot(PIDS[0])
    start_and_activate(rig)
    taken = rig.identity + ".retired"
    with open(taken, "wb") as fh:
        fh.write(b"old-retired")
    monkeypatch.setattr(cli.secrets, "token_hex", lambda n=4: "deadbeef")
    assert rig.rotate("--complete") == 0
    out = capsys.readouterr().out
    assert "rotation complete" in out
    fallback = rig.identity + ".retired.deadbeef"
    assert os.path.exists(fallback)
    with open(taken, "rb") as fh:
        assert fh.read() == b"old-retired"



def test_second_rotation_refused_while_the_first_is_incomplete(rig, capsys):
    rig.snapshot(PIDS[0])
    start_and_activate(rig)
    # the identity files are swapped by hand without --complete (what the old --complete did)
    os.replace(rig.identity, rig.retired)
    os.replace(rig.new, rig.identity)
    assert rig.rotate() == 0                                  # enroll + confirm work ...
    rig.remember_new_identity()
    third = rig.pending_key()
    r = rig.admin_activate(third)                             # ... but activation is refused
    assert r.status_code == 409 and r.json()["error"]["code"] == "rotation_incomplete"
    assert rig.key_states() == ["retired", "active", "pending"]
    assert rig.unwrap_sha(rig.retired, PIDS[0]) == rig.s_sha[PIDS[0]]
    assert rig.leak_count(capsys) == 0


def test_capturing_snapshots_are_skipped_and_reported(rig, capsys):
    rig.snapshot(PIDS[0])
    rig.snapshot(PIDS[1], state="capturing")
    new = start_and_activate(rig)
    capturing_key = rig.file_sha(rig.key_path(PIDS[1]))
    capsys.readouterr()
    assert rig.rotate("--complete") == 1
    assert "1 snapshots still capturing; re-run --complete later" in capsys.readouterr().err
    assert rig.row_key(PIDS[0]) == new and rig.row_key(PIDS[1]) == rig.old_key
    assert rig.file_sha(rig.key_path(PIDS[1])) == capturing_key
    assert rig.file_sha(rig.identity) == rig.old_sha and not os.path.lexists(rig.retired)

    rig.conn.execute("UPDATE snapshots SET state='saved' WHERE public_id=?", (PIDS[1],))   # capture ends
    assert rig.rotate("--complete") == 0
    assert [rig.row_key(p) for p in PIDS[:2]] == [new, new]
    assert [rig.unwrap_sha(rig.identity, p) for p in PIDS[:2]] == [rig.s_sha[p] for p in PIDS[:2]]
    assert rig.leak_count(capsys) == 0


def test_crash_between_file_replace_and_row_update_is_completed(rig, capsys):
    rig.snapshot(PIDS[0])
    rig.snapshot(PIDS[1])
    new = start_and_activate(rig)
    with open(rig.new, "rb") as fh:
        new_recipient = agecli.recipient_of(fh.read())
    # the API replaced PIDS[0]'s key.age with the new wrap, then died before the UPDATE
    with open(rig.identity, "rb") as fh:
        s = agecli.decrypt_file(fh.read(), rig.key_path(PIDS[0]))
    with open(rig.key_path(PIDS[0]), "wb") as fh:
        fh.write(agecli.encrypt_to(new_recipient, s))
    del s
    assert rig.row_key(PIDS[0]) == rig.old_key
    assert rig.unwrap_sha(rig.identity, PIDS[0]) == "fail"

    assert rig.rotate("--complete") == 0
    assert [rig.row_key(p) for p in PIDS[:2]] == [new, new]
    assert [rig.unwrap_sha(rig.identity, p) for p in PIDS[:2]] == [rig.s_sha[p] for p in PIDS[:2]]
    rewraps = rig.conn.execute(
        "SELECT COUNT(*) FROM audit_events WHERE action='snapshot_rewrap'").fetchone()[0]
    assert rewraps == 2
    assert rig.leak_count(capsys) == 0


def test_a_key_age_neither_identity_opens_stops_without_renaming(rig, capsys):
    rig.snapshot(PIDS[0])
    _stranger, stranger_recipient = agecli.keygen()
    rig.secrets.append(_stranger)
    rig.snapshot(PIDS[1], recipient=stranger_recipient)
    start_and_activate(rig)
    capsys.readouterr()
    assert rig.rotate("--complete") == 1
    assert agecli.DECRYPT_FAILED in capsys.readouterr().err
    assert rig.row_key(PIDS[1]) == rig.old_key
    assert rig.file_sha(rig.identity) == rig.old_sha and not os.path.lexists(rig.retired)
    assert rig.leak_count(capsys) == 0
