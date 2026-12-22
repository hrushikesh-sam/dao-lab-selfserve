"""`daolab init | sync | add-user | reserve | status` — init/sync/add-user open the DB
directly; reserve/status are thin HTTP clients over DAOLAB_API_URL using DAOLAB_TOKEN."""
import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import timedelta
from typing import NoReturn, cast

from . import agecli, catalog, config, keys, migrations, models


def _die(msg: str) -> NoReturn:
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(1)


def _api(method: str, path: str, body: dict | None = None, raw: bool = False):
    settings = config.settings
    req = urllib.request.Request(
        settings.api_url.rstrip("/") + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {settings.token}",
                 **({"Content-Type": "application/json"} if body is not None else {})})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = resp.read()
            return data if raw else json.loads(data)
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read())["error"]
            _die(f"{err['code']}: {err['message']}")
        except (ValueError, KeyError):
            _die(f"http {e.code}")
    except urllib.error.URLError as e:
        _die(f"api unreachable at {settings.api_url}: {e.reason}")


def cmd_init(args) -> int:
    conn = models.connect(config.settings.db_path)
    try:
        applied = models.init_db(conn)
    except (migrations.SchemaTooNew, migrations.RevertedSchema) as e:
        _die(str(e))
    catalog.seed_usecases(conn)
    planned = conn.execute("SELECT COUNT(*) FROM usecases WHERE yaml_path IS NULL").fetchone()[0]
    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    print(f"db: {config.settings.db_path} (journal_mode={mode})")
    print(f"schema: v{migrations.current_version(conn)}"
          + (f" (applied: {', '.join(f'v{v}' for v in applied)})" if applied else " (up to date)"))
    print(f"usecases seeded: {planned} planned + diy")
    return 0


def cmd_sync(args) -> int:
    conn = models.connect(config.settings.db_path)
    try:
        result = catalog.sync(conn)
    except catalog.SyncError as e:
        for line in e.errors:
            print(line, file=sys.stderr)
        return 1
    for s in result["setups"]:
        print(f"setups: {s['name']} (pool {s['pool']}, capabilities: {', '.join(s['capabilities'])})")
    for u in result["usecases"]:
        print(f"usecases: {u['name']} (variant {u['variant']}) -> active")
    print("ok")
    return 0


def cmd_add_user(args) -> int:
    name = args.username
    if (not isinstance(name, str) or not name.strip() or "{{" in name or "{%" in name
            or "{#" in name or any(c in name for c in "\x7f\x85\u2028\u2029")
            or any(ord(c) < 0x20 for c in name)):
        _die("username: must not be empty or contain control characters or {{ {% {#")
    try:
        with open(args.pubkey_path, encoding="utf-8") as fh:
            text = fh.read()
    except (OSError, UnicodeDecodeError) as e:
        _die(f"cannot read {args.pubkey_path}: {type(e).__name__}")
    keys, bad = [], []
    for i, ln in enumerate(models.ssh_key_lines(text), 1):
        if ln.startswith("#"):
            continue                                 # a key file's comment line
        if models.ssh_key_line_ok(ln):
            keys.append(ln)
        else:
            bad.append(i)
    if bad or not keys or len(keys) > 5:
        _die(f"{args.pubkey_path}: not a valid SSH public key file (1-5 keys, ASCII comments "
             "without braces or control characters)")
    pubkey = "\n".join(keys)
    token = secrets.token_urlsafe(32)
    expires = _token_expiry()
    conn = models.connect(config.settings.db_path)
    try:
        fields = {"role": args.role, "token_hash": hashlib.sha256(token.encode()).hexdigest(),
                  "ssh_pubkey": pubkey, "token_expires_at": expires}
        row = conn.execute("SELECT id FROM users WHERE username = ?", (args.username,)).fetchone()
        if args.rotate and row:
            # same user, new token (and key, role): the old token stops working, but the user's
            # reservations stay - deleting them would orphan a live one, its app still on the board
            models.update(conn, "users", row["id"], fields)
        else:
            models.insert(conn, "users", {"username": args.username, **fields})
    except sqlite3.IntegrityError:
        _die(f"duplicate user: {args.username} (pass --rotate to replace it)")
    print(f"token: {token}")
    print(f"expires: {expires or 'never (DAOLAB_TOKEN_TTL_DAYS=0)'}")
    return 0


def _token_expiry() -> str | None:
    """B-101 (J13): when a token issued now stops working; None when DAOLAB_TOKEN_TTL_DAYS=0."""
    days = config.settings.token_ttl_days
    if days <= 0:
        return None
    return models.format_ts(models.parse_ts(models.utcnow()) + timedelta(days=days))


def cmd_revoke_token(args) -> int:
    """B-101 (J13): the user's token stops working now. The row stays (reservations and audit
    events reference it); `add-user --rotate` issues a new token later."""
    conn = models.connect(config.settings.db_path)
    row = conn.execute("SELECT id FROM users WHERE username = ?", (args.username,)).fetchone()
    if row is None:
        _die(f"unknown user: {args.username}")
    models.update(conn, "users", row["id"], {
        "token_hash": hashlib.sha256(secrets.token_bytes(32)).hexdigest(),   # nobody holds it
        "token_expires_at": models.utcnow()})
    print(f"revoked: {args.username}")
    return 0


def cmd_reserve(args) -> int:
    body = {"usecase": args.usecase, "start_at": args.start, "hours": args.hours}
    if args.password:
        body["ssh_pubkey"] = ""                       # no key: the API generates a password
    elif args.ssh_key:
        try:
            body["ssh_pubkey"] = open(args.ssh_key).read()
        except OSError as e:
            _die(f"cannot read {args.ssh_key}: {e}")
    if args.setup:
        body["setup"] = args.setup
    if args.template:
        templates = {}
        for item in args.template:
            if "=" not in item:
                _die(f"--template must be HOST=TEMPLATE, got: {item}")
            host, template = item.split("=", 1)
            templates[host] = template
        body["templates"] = templates
    r = cast("dict", _api("POST", "/reservations", body))
    print(f"id: {r['id']}  setup: {r['setup']}  state: {r['state']}")
    print(f"slot: {r['start_at']} -> {r['end_at']}")
    if r.get("access"):
        how = "a generated password (shown once the slot is live)" \
            if r["access"]["auth"] == "password" else "your SSH key"
        print(f"access: {r['access']['ssh']}  with {how}")
    if r["shifted"]:
        print(f"shifted from {r['requested_start_at']}")
    return 0


def cmd_status(args) -> int:
    rows = cast("list", _api("GET", "/reservations" + ("?all=1" if args.all else "")))
    if not rows:
        print("no reservations")
        return 0
    print(f"{'id':<4}{'usecase':<18}{'setup':<10}{'state':<12}{'start_at':<22}end_at")
    for r in rows:
        print(f"{r['id']:<4}{r['usecase']:<18}{r['setup']:<10}{r['state']:<12}"
              f"{r['start_at']:<22}{r['end_at']}")
        if r["state"] in ("ready", "active"):
            acc = r.get("access")
            if acc:
                print(f"      {acc['ssh']}   (dpu)" +
                      (f"   password: {acc['password']}" if acc.get("password") else ""))
            for vm in r["vms"]:
                if vm["ssh"]:
                    print(f"      {vm['ssh']}   ({vm['role']})")
    return 0


def cmd_key_init(args) -> int:
    path = os.path.expanduser(config.settings.identity_file)
    if not path or os.path.lexists(path):
        _die("identity file already exists")
    parent = os.path.dirname(path) or "."
    try:
        if os.path.islink(parent):
            _die("unsafe identity directory")
        if not os.path.isdir(parent):
            if os.path.lexists(parent):
                _die("unsafe identity directory")
            os.makedirs(parent, mode=0o700)
            if os.name == "posix":
                os.chmod(parent, 0o700)
        elif os.name == "posix":
            info = os.stat(parent)
            if info.st_uid != os.getuid() or info.st_mode & 0o022:
                _die("unsafe identity directory")
    except OSError as exc:
        _die(f"cannot secure identity directory: {type(exc).__name__}")
    try:
        agecli.version()
        identity, recipient = agecli.keygen()
    except agecli.AgeError as exc:
        _die(exc.message)
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        _die("identity file already exists")
    except OSError as exc:
        _die(f"cannot create identity file: {type(exc).__name__}")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(identity)
            fh.flush()
            os.fsync(fh.fileno())
    except OSError as exc:
        try:
            os.unlink(path)
        except OSError:
            pass
        _die(f"cannot write identity file: {type(exc).__name__}")
    try:
        result = cast("dict", _api("POST", "/keys", {"recipient": recipient}))
    except SystemExit:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    print(f"fingerprint: {result.get('fingerprint', keys.fingerprint(recipient))}")
    print("next: ask an admin to activate your pending key")
    return 0


def cmd_key_status(args) -> int:
    rows = cast("list", _api("GET", "/keys"))
    if not rows:
        print("no keys")
        return 0
    print(f"{'id':<6}{'fingerprint':<66}{'state':<12}{'activated_at'}")
    for row in rows:
        print(f"{row['id']:<6}{row['fingerprint']:<66}{row['state']:<12}"
              f"{row['activated_at'] or '-'}")
    return 0


def _write_identity_file(path: str, identity: bytes) -> None:
    parent = os.path.dirname(path) or "."
    if os.path.islink(parent):
        _die("unsafe identity directory")
    if not os.path.isdir(parent):
        if os.path.lexists(parent):
            _die("unsafe identity directory")
        os.makedirs(parent, mode=0o700)
        if os.name == "posix":
            os.chmod(parent, 0o700)
    elif os.name == "posix":
        info = os.stat(parent)
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            _die("unsafe identity directory")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(identity)
            fh.flush()
            os.fsync(fh.fileno())
    except OSError:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise


def _read_identity_files(*paths: str) -> list[bytes]:
    out = []
    for path in paths:
        try:
            with open(path, "rb") as fh:
                out.append(fh.read())
        except OSError as exc:
            _die(f"cannot read identity file: {type(exc).__name__}")
    return out


def _new_key_is_active(status: dict, new_fp: str) -> bool:
    return status.get("old_key_id") is not None and status.get("active_fingerprint") == new_fp


NOT_ACTIVE = ("the new key is not active yet: ask an admin to activate it, then run "
              "`daolab key rotate --complete` again (identity files unchanged)")


def _unwrap_with(identity: bytes, sealed: bytes) -> bytes:
    """S from key.age bytes, through a 0600 file in a fresh temp dir removed before returning."""
    tmpdir = tempfile.mkdtemp(prefix="daolab-rotate-")
    key_path = os.path.join(tmpdir, "key.age")
    try:
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(sealed)
        return agecli.decrypt_file(identity, key_path)
    finally:
        for target, remove in ((key_path, os.unlink), (tmpdir, os.rmdir)):
            try:
                remove(target)
            except OSError:
                pass


def _rewrap(public_id: str, old_identity: bytes, new_identity: bytes, new_recipient: str,
            new_key_id: int) -> None:
    sealed = cast("bytes", _api("GET", f"/snapshots/{public_id}/key.age", raw=True))
    try:
        try:
            s = _unwrap_with(old_identity, sealed)
        except agecli.AgeError as old_exc:
            # crash window: the API replaced key.age but did not update the row. If the new
            # identity opens it, upload the same bytes again so the row update completes.
            try:
                s = _unwrap_with(new_identity, sealed)
            except agecli.AgeError:
                raise old_exc from None
            del s
            key_age = sealed
        else:
            key_age = agecli.encrypt_to(new_recipient, s)
            del s
    except agecli.AgeError as exc:
        _die(exc.message)
    except OSError as exc:
        _die(f"cannot prepare key.age: {type(exc).__name__}")
    _api("PUT", f"/snapshots/{public_id}/key.age",
         {"key_age_b64": base64.b64encode(key_age).decode("ascii"), "key_id": new_key_id})


def _rotate_complete(identity_path: str, new_path: str) -> int:
    old_identity, new_identity = _read_identity_files(identity_path, new_path)
    try:
        new_recipient = agecli.recipient_of(new_identity)
    except agecli.AgeError as exc:
        _die(exc.message)
    new_fp = keys.fingerprint(new_recipient)
    status = cast("dict", _api("GET", "/keys/rotation"))
    if not _new_key_is_active(status, new_fp):
        _die(NOT_ACTIVE)
    for public_id in status.get("snapshot_ids") or []:
        _rewrap(public_id, old_identity, new_identity, new_recipient, status["new_key_id"])
    status = cast("dict", _api("GET", "/keys/rotation"))
    capturing = status.get("capturing", 0)
    if capturing:
        _die(f"{capturing} snapshots still capturing; re-run --complete later")
    if status.get("remaining", 0) != 0:
        _die("rotation incomplete: snapshots remain on the old key")
    if not _new_key_is_active(status, new_fp):           # re-checked right before the renames
        _die(NOT_ACTIVE)
    retired = identity_path + ".retired"
    if os.path.lexists(retired):
        retired = identity_path + ".retired." + secrets.token_hex(4)
        if os.path.lexists(retired):
            _die("retired identity file already exists")
    os.replace(identity_path, retired)
    os.replace(new_path, identity_path)
    print("rotation complete")
    return 0


def _rotate_confirm(new_path: str) -> int:
    """Re-answer the rotate challenge for the existing .new identity (e.g. after the admin's
    activation was refused as rotation_challenge_expired)."""
    if not os.path.lexists(new_path):
        _die("no rotation in progress: run `daolab key rotate` first")
    new_identity, = _read_identity_files(new_path)
    try:
        new_recipient = agecli.recipient_of(new_identity)
    except agecli.AgeError as exc:
        _die(exc.message)
    fp = keys.fingerprint(new_recipient)
    rows = cast("list", _api("GET", "/keys"))
    pending = [r for r in rows if r.get("state") == "pending" and r.get("fingerprint") == fp]
    if not pending:
        _die("no pending key matches the new identity: delete the .new identity file and run "
             "`daolab key rotate` to start over")
    challenge_id, nonce_b64 = answer("rotate", fp)
    _api("POST", "/keys/rotation/confirm", {"challenge_id": challenge_id, "nonce_b64": nonce_b64, "fingerprint": fp})
    print(f"pending key: {pending[0].get('id')}")
    print(f"fingerprint: {fp}")
    print("next: ask an admin to activate the pending key within 10 minutes, then run "
          "`daolab key rotate --complete`")
    return 0


def cmd_key_rotate(args) -> int:
    identity_path = os.path.expanduser(config.settings.identity_file)
    new_path = identity_path + ".new"
    if args.complete:
        return _rotate_complete(identity_path, new_path)
    if args.confirm:
        return _rotate_confirm(new_path)

    if os.path.lexists(new_path):
        _die("a rotation is already in progress (the .new identity file exists): run "
             "`daolab key rotate --confirm` if the activation was refused as expired, "
             "`daolab key rotate --complete` once the new key is active, or delete the .new "
             "file to start over (only while the new key is not active)")
    try:
        agecli.version()
        new_identity, new_recipient = agecli.keygen()
    except agecli.AgeError as exc:
        _die(exc.message)
    try:
        _write_identity_file(new_path, new_identity)
    except OSError as exc:
        _die(f"cannot create identity file: {type(exc).__name__}")
    try:
        enrolled = cast("dict", _api("POST", "/keys", {"recipient": new_recipient}))
    except SystemExit:
        try:
            os.unlink(new_path)
        except OSError:
            pass
        raise
    fp = enrolled.get("fingerprint") or keys.fingerprint(new_recipient)
    challenge_id, nonce_b64 = answer("rotate", fp)
    _api("POST", "/keys/rotation/confirm", {"challenge_id": challenge_id, "nonce_b64": nonce_b64, "fingerprint": fp})
    print(f"pending key: {enrolled.get('id')}")
    print(f"fingerprint: {fp}")
    print("next: ask an admin to activate the pending key, then run `daolab key rotate --complete`")
    return 0


def cmd_key(args) -> int:
    handler = {"init": cmd_key_init, "status": cmd_key_status, "rotate": cmd_key_rotate}[args.key_command]
    return handler(args)


def answer(purpose: str, target_ref: str) -> tuple[int, str]:
    result = cast("dict", _api("POST", "/challenges", {"purpose": purpose,
                                                       "target_ref": target_ref}))
    identity_path = os.path.expanduser(config.settings.identity_file)
    try:
        with open(identity_path, "rb") as fh:
            identity = fh.read()
    except OSError as exc:
        _die(f"cannot read identity file: {type(exc).__name__}")
    ciphertext = result["ciphertext"]
    if isinstance(ciphertext, str):
        ciphertext = ciphertext.encode("ascii")
    fd, path = tempfile.mkstemp(prefix="daolab-challenge-", suffix=".age")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(ciphertext)
        os.chmod(path, 0o600)
        nonce = agecli.decrypt_file(identity, path)
    except agecli.AgeError as exc:
        _die(exc.message)
    except OSError as exc:
        _die(f"cannot prepare challenge ciphertext: {type(exc).__name__}")
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    return result["challenge_id"], base64.b64encode(nonce).decode("ascii")


def cmd_approvals_cancel(args) -> int:
    challenge_id, nonce_b64 = answer("cancel_delete", f"approval:{args.approval_id}")
    _api("POST", f"/approvals/{args.approval_id}/cancel",
         {"challenge_id": challenge_id, "nonce_b64": nonce_b64})
    print(f"cancelled: {args.approval_id}")
    return 0


def cmd_approvals(args) -> int:
    handler = {"cancel": cmd_approvals_cancel}[args.approval_command]
    return handler(args)


def cmd_snapshots(args) -> int:
    rows = cast("list", _api("GET", "/snapshots"))
    if not rows:
        print("no snapshots")
        return 0
    print(f"{'public_id':<34}{'state':<10}{'created_at':<22}{'held_by'}")
    for r in rows:
        print(f"{r['public_id']:<34}{r['state']:<10}{r['created_at']:<22}{r.get('held_by') or '-'}")
    return 0


SNAPSHOT_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_DOWNLOAD_FILES = (("key.age", "key.age"), ("hdr.json", "hdr.json"), ("payload", "age"))


def _private_download_dir(out: str) -> None:
    """`out` exists as a real directory (made 0700 if new) that no other user can write to."""
    try:
        if not os.path.lexists(out):
            os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
            os.mkdir(out, 0o700)
            os.chmod(out, 0o700)
        st = os.lstat(out)
    except OSError as e:
        _die(f"{out}: {e.strerror}")
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        _die(f"{out}: not a directory (a symlink is refused)")
    if st.st_mode & 0o022:
        _die(f"{out}: group- or world-writable; use a private directory (chmod 700)")


def cmd_snapshot_download(args) -> int:
    """AUD-12: the id is checked before any request; the files land 0600 in a private directory
    and are never overwritten (O_EXCL) or written through a symlink (O_NOFOLLOW)."""
    public_id, out = args.public_id, args.dir
    if not SNAPSHOT_ID_RE.fullmatch(public_id):
        _die("public_id: must be 32 lowercase hex characters")
    _private_download_dir(out)
    targets = [(suffix, os.path.join(out, f"{public_id}.{name}")) for suffix, name in _DOWNLOAD_FILES]
    for _suffix, path in targets:
        if os.path.lexists(path):
            _die(f"{path} exists; not overwriting it")
    blobs = [(path, _api("GET", f"/snapshots/{public_id}/{suffix}", raw=True))
             for suffix, path in targets]
    for path, data in blobs:
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            _die(f"{path} exists; not overwriting it")
        except OSError as e:
            _die(f"{path}: {e.strerror}")
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
    print(f"downloaded: {public_id}")
    return 0


def cmd_snapshot_delete(args) -> int:
    challenge_id, nonce_b64 = answer("delete", f"snapshot:{args.public_id}")
    _api("POST", f"/snapshots/{args.public_id}/delete",
         {"challenge_id": challenge_id, "nonce_b64": nonce_b64})
    print(f"held: {args.public_id}")
    return 0


def cmd_snapshot_cancel(args) -> int:
    challenge_id, nonce_b64 = answer("cancel_delete", f"snapshot:{args.public_id}")
    _api("POST", f"/snapshots/{args.public_id}/cancel-delete",
         {"challenge_id": challenge_id, "nonce_b64": nonce_b64})
    print(f"cancelled: {args.public_id}")
    return 0


def cmd_snapshot(args) -> int:
    handler = {"delete": cmd_snapshot_delete, "cancel-delete": cmd_snapshot_cancel,
               "download": cmd_snapshot_download}[args.snapshot_command]
    return handler(args)


RESTORE_POLL_SEC = 2
RESTORE_WAIT_SEC = 30 * 60


def _unwrap_key(sealed: bytes) -> bytes:
    """S from key.age with the local identity (B-108b): age gets the identity on its stdin and
    key.age as a 0600 file in a new 0700 temp dir; both are removed before this returns. S itself
    is never written anywhere."""
    identity_path = os.path.expanduser(config.settings.identity_file)
    try:
        with open(identity_path, "rb") as fh:
            identity = fh.read()
    except OSError as exc:
        _die(f"cannot read identity file: {type(exc).__name__}")
    tmpdir = tempfile.mkdtemp(prefix="daolab-restore-")      # mode 0700
    path = os.path.join(tmpdir, "key.age")
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                     0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(sealed)
        return agecli.decrypt_file(identity, path)
    except agecli.AgeError as exc:
        _die(exc.message)
    except OSError as exc:
        _die(f"cannot prepare key.age: {type(exc).__name__}")
    finally:
        for target, remove in ((path, os.unlink), (tmpdir, os.rmdir)):
            try:
                remove(target)
            except OSError:
                pass


def cmd_restore(args) -> int:
    """`daolab restore <reservation_id> <public_id>`: unwrap S from the snapshot's key.age with
    the local identity, hand it to the API (POST /reservations/{id}/restore), then wait for the
    restore job and print how it ended. S is never printed or written."""
    sealed = cast("bytes", _api("GET", f"/snapshots/{args.public_id}/key.age", raw=True))
    s = _unwrap_key(sealed)
    body = {"public_id": args.public_id, "s_b64": base64.b64encode(s.strip()).decode("ascii")}
    del s
    try:
        result = cast("dict", _api("POST", f"/reservations/{args.reservation_id}/restore", body))
    finally:
        del body
    job_id = result["job_id"]
    print(f"restore job {job_id}: queued")
    waited = 0
    while True:
        job = cast("dict", _api("GET", f"/jobs/{job_id}"))
        if job["state"] in models.JOB_TERMINAL_STATES:
            break
        if waited >= RESTORE_WAIT_SEC:
            _die(f"restore job {job_id}: still {job['state']} after {waited // 60} min; "
                 f"see `GET /jobs/{job_id}`")
        time.sleep(RESTORE_POLL_SEC)
        waited += RESTORE_POLL_SEC
    if job["state"] == "succeeded":
        print(f"restore job {job_id}: succeeded")
        return 0
    print(f"restore job {job_id}: failed" + (f" ({job['error']})" if job.get("error") else ""))
    return 1


def main() -> None:
    parser = argparse.ArgumentParser(prog="daolab", description="DAO use-case reservation system")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="create the DB and seed the use-case catalog")
    sub.add_parser("sync", help="mirror usecases/ + setups/ YAML into the DB")

    p = sub.add_parser("add-user", help="create a user and print their token once")
    p.add_argument("username")
    p.add_argument("pubkey_path")
    p.add_argument("--role", choices=("admin", "user"), default="user")
    p.add_argument("--rotate", action="store_true",
                   help="if the user exists, give them a new token (and this key and role); "
                        "their reservations are kept (dev seeding)")

    p = sub.add_parser("revoke-token", help="make a user's token stop working now")
    p.add_argument("username")

    p = sub.add_parser("reserve", help="reserve a use case (or diy) via the API")
    p.add_argument("usecase")
    p.add_argument("start", help="YYYY-MM-DDTHH:MM[:SS] (UTC) or 'now'")
    p.add_argument("--hours", type=int, default=1)
    p.add_argument("--setup", help="diy only: setup name")
    p.add_argument("--template", action="append", metavar="HOST=TEMPLATE",
                   help="diy only: repeatable, one per VM host of the setup")
    p.add_argument("--ssh-key", metavar="PUBKEY_PATH",
                   help="log in with this public key instead of your registered one")
    p.add_argument("--password", action="store_true",
                   help="no key: get a generated password for this reservation")

    p = sub.add_parser("status", help="list reservations via the API")
    p.add_argument("--all", action="store_true", help="every user's (admin token required)")

    p = sub.add_parser("key", help="manage your local age recovery key")
    key_sub = p.add_subparsers(dest="key_command", required=True)
    key_sub.add_parser("init", help="create an identity locally and enroll its recipient")
    key_sub.add_parser("status", help="list your enrolled keys via the API")
    r = key_sub.add_parser("rotate", help="rotate your local recovery key")
    rot = r.add_mutually_exclusive_group()
    rot.add_argument("--complete", action="store_true", help="rewrap snapshots to the new key and retire the old identity")
    rot.add_argument("--confirm", action="store_true",
                     help="answer a fresh rotate challenge for the pending new key (after an expired one)")

    p = sub.add_parser("approvals", help="act on approvals visible to you")
    approval_sub = p.add_subparsers(dest="approval_command", required=True)
    cancel = approval_sub.add_parser("cancel", help="cancel an approved hold with your key")
    cancel.add_argument("approval_id", type=int)

    sub.add_parser("snapshots", help="list your snapshots")
    p = sub.add_parser("snapshot", help="manage snapshots")
    snap_sub = p.add_subparsers(dest="snapshot_command", required=True)
    d = snap_sub.add_parser("delete", help="place a 24h own-delete hold")
    d.add_argument("public_id")
    c2 = snap_sub.add_parser("cancel-delete", help="cancel an own-delete hold")
    c2.add_argument("public_id")
    dl = snap_sub.add_parser("download", help="download snapshot files")
    dl.add_argument("public_id")
    dl.add_argument("dir")

    p = sub.add_parser("restore", help="restore a saved snapshot into your active reservation")
    p.add_argument("reservation_id", type=int)
    p.add_argument("public_id")

    args = parser.parse_args()
    handler = {"init": cmd_init, "sync": cmd_sync, "add-user": cmd_add_user,
               "revoke-token": cmd_revoke_token,
               "reserve": cmd_reserve, "status": cmd_status, "key": cmd_key,
               "approvals": cmd_approvals, "snapshots": cmd_snapshots,
               "snapshot": cmd_snapshot, "restore": cmd_restore}[args.command]
    sys.exit(handler(args))


if __name__ == "__main__":
    main()
