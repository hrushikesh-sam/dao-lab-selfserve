# B-108b — Stage 0 findings (read-only)

BASE = `9007aa9e552bf22823ed4d7696c496bce8026649` (merge of PR #33, B-108a). All file:line refs are at BASE.

## 1. Facts: what B-108b builds on

### B-108a endpoints and helpers (service/api.py)
| What | Where | Shape |
|---|---|---|
| `GET /snapshots` | api.py:1371 | own rows: `public_id, setup, state, created_at, delete_after, held_by` (`_snapshot_object`, api.py:1349) |
| `GET /snapshots/{public_id}/key.age` | api.py:1388 | `FileResponse` of `<root>/u<uid>/<pid>.key.age`, raw bytes |
| `GET /snapshots/{public_id}/hdr.json` | api.py:1393 | same, `.hdr.json` |
| `GET /snapshots/{public_id}/payload` | api.py:1398 | same, `.age` |
| `_snapshot_row(conn, public_id)` | api.py:1360 | row or 404 `not_found` |
| `_snapshot_owner(row, user)` | api.py:1366 | not owner and not admin -> 404 `not_found` (no existence leak) |
| `_snapshot_file(...)` | api.py:1378 | owner/admin, `state == 'saved'` else 404; file missing -> 404 `not_found` "snapshot file missing" |
| `_owned_reservation(conn, res_id, user)` | api.py:989 | unknown -> 404; not owner and not admin -> 403 `forbidden` "not your reservation" |
| `GET /jobs/{job_id}` | api.py:1164 | `job_object` (api.py:390): `id, reservation_id, kind, state, attempt, trace_id, log_path, log_tail, error, steps, started_at, finished_at, created_at, updated_at`; owner/admin |
| validation handler | api.py:55-64 | 422 `validation_error`, message = `loc: msg` of the FIRST error only; never the input value |
| `_decode_nonce` | api.py:703 | pattern for a body field decoded in the handler: fixed `"<field>: invalid"` 422 |
| `startup_checks` | api.py:81-99 | `hostcheck.require_safe_swap()` at startup only when `snapshots_in_use` |

### B-108a CLI (service/cli.py)
- `_api(method, path, body=None, raw=False)` cli.py:25 — on HTTP error prints `error: <code>: <message>` and exits 1.
- `answer()` cli.py:267 — the existing pattern for decrypting a ciphertext with the local identity: `agecli.decrypt_file(identity, path)` with `tempfile.mkstemp` (cli.py:279) + chmod 0600 + unlink in `finally`.
- `cmd_snapshot_download` cli.py:321 (GET key.age / hdr.json / payload with `raw=True`).

### B-107 / B-105 helpers
- `tickets.write(user_id, public_id, s, *, mountinfo=DEFAULT_MOUNTINFO)` tickets.py:128: calls `hostcheck.require_safe_swap()` itself first, validates ids and S (one trailing newline stripped, tickets.py:87), `ensure_dir` checks the dir is 0700, owned by euid and **on tmpfs per mountinfo**. Raises `TicketError("ticket:invalid")`. Logs ids only.
- `tickets.take` tickets.py:157: matches `<rand32>-<uid>-<pid>`; **two matches -> both unlinked, `ticket:ambiguous`**.
- `hostcheck.require_safe_swap()` hostcheck.py:49 -> `HostCheckError(fixed message)`.
- `agecli.IDENTITY_RE` agecli.py:9 is `^...$` (a `$` also matches before one trailing `\n`, so the API uses `fullmatch` on the value without its newline). `agecli.recipient_of(identity)` agecli.py:101 (runs `age --version` checks, then `age-keygen -y -`, identity on stdin; `AgeError` with fixed codes). `agecli.decrypt_file(identity, path)` agecli.py:124 (identity on stdin, ciphertext as a file).

### B-110 engine side (merged)
- `models.JOB_KINDS` / `MUTATING_JOB_KINDS` include `restore` (models.py:598-599); `models.create_job(conn, res_id, "restore", snapshot_id=...)` (models.py:620).
- `engine.EXPECTED_STATES["restore"] = ("active",)` (engine.py:182).
- `_restore_checks` (engine.py:789) re-checks everything (snapshots on, owner, same setup, saved, unheld, files, strict hdr.json); `_run_restore` (engine.py:901) does the swap check, then `tickets.take(res["user_id"], pid, ...)` (engine.py:920) — so the ticket must be written under the **reservation owner's** user id — then `recipient_of(S) == hdr s_recipient`.
- The engine reads the ticket with `mountinfo=engine.TICKET_MOUNTINFO` (a module constant tests monkeypatch). `tickets.write`'s default argument is bound at definition, so the API needs the same kind of constant to be testable (plan: `api.TICKET_MOUNTINFO`).

### How "a running mutating job on the setup" is detected today
- `models.running_mutating_job(conn, setup_id)` models.py:660: a `running` job of a `MUTATING_JOB_KINDS` kind on any reservation of the setup. **Pending jobs do not count.**
- Only caller: the engine's `_claim` (engine.py:990-1003): a mutating job stays `pending` while another one is running on its setup (single-flight).

### aba.py (B-114-tools) calls — contract to keep
- preflight aba.py:473: `POST /reservations/0/restore {}` must answer **422** (or `not_found`). With a pydantic model, an empty body is a 422 before the handler runs: OK.
- aba.py:583-587: body `{"public_id": pid, "s_b64": b64(S.strip())}` (no newline), response must have an int `job_id` at the top level; then polls `GET /jobs/{job}` for `state` in `succeeded|failed`.
- tests/test_acceptance_tools.py:479 fakes this as `{"job_id": 5}`. **No mismatch** with the §8 contract: the endpoint returns `202 {"job_id": <int>}`.

## 2. Plan
- api.py: `RestoreRequest(public_id: str, s_b64: str, extra="forbid")`; `TICKET_MOUNTINFO = tickets.DEFAULT_MOUNTINFO`; `POST /reservations/{res_id}/restore` (202) in the order of the task text: owner only -> `active` -> snapshot (own, saved, unheld, same setup) -> setup `snapshot_enabled = 1` -> not busy -> `require_safe_swap()` -> decode S (+ IDENTITY_RE) -> hdr.json `s_recipient` == `recipient_of(S)` -> in one `BEGIN IMMEDIATE`: re-read state + busy, `tickets.write`, `create_job(..., "restore", snapshot_id=...)`, commit -> `del` S -> `{"job_id": id}`.
- cli.py: `daolab restore <reservation_id> <public_id>`: GET key.age (raw) -> 0700 temp dir + 0600 file (O_EXCL) -> `agecli.decrypt_file` -> S -> POST -> `del` S -> poll `GET /jobs/{id}` until `succeeded|failed` -> print `restore job <id>: <state>` (+ the job's error code when failed); exit 1 when failed.
- Tests: tests/test_api_restore.py, tests/test_cli_restore.py; both added to mock_suite.sh group `restore`.

## 3. Decisions taken (each a question with a safe default; I continue with the default)
- **Q1 busy = pending OR running mutating job** on the setup (stricter than "running" in the task text). Why: a second POST while the first restore job is still `pending` would write a second ticket for the same (user, public_id); the engine's `take` then finds two, unlinks both and fails with `ticket:ambiguous`, and the second job fails with `ticket:missing` — both restores lost. Counting pending jobs refuses the second POST with 409 `busy` instead. Done in api.py with one SQL query (models.py is not in FILES); `models.running_mutating_job` is not changed. If Rama wants "running only", it is a one-line change.
- **Q2 admin**: "owner only" means an admin gets 403 `forbidden` on another user's reservation (the ticket is the owner's, an admin has no user identity). An admin may restore on their own reservation like any owner.
- **Q3 error codes the task does not name** (all fixed text, no S): not owner 403 `forbidden`; not active 409 `invalid_state`; unknown / not-own snapshot 404 `not_found` (no existence leak, as B-108a); not saved 409 `snapshot_not_saved`; held 409 `snapshot_held`; other setup 409 `snapshot_wrong_setup`; setup snapshots off 409 `snapshots_disabled`; busy 409 `busy` (task); swap 503 `swap_unsafe`; bad s_b64 / not an identity 422 `validation_error` "s_b64: invalid" (same shape as `_decode_nonce`); key mismatch 422 `snapshot_key_mismatch` (task); hdr.json missing 404 `not_found` "snapshot file missing" (as `_snapshot_file`), unreadable/bad `s_recipient` 409 `snapshot_bad_header`; `AgeError` 503 `age_unavailable` (message = the fixed agecli code); `TicketError` 503 `ticket_unavailable` (message = the fixed `ticket:*` code).
- **Q4 no audit row from the API**: `models.AUDIT_ACTIONS` is closed and models.py is not in FILES; the engine already audits `snapshot_restore` with the result. The job row (with `snapshot_id`) records the request.
- **Q5 CLI poll**: every 2 s, give up after 30 min (exit 1, "still <state>"); the job keeps running on the server.

## 4. Risks / notes for Rama
- R1 (pre-existing, B-108a, not changed): `GET /snapshots/{pid}/key.age` serves held rows (api.py:1380 checks `state` only; DDL v4.1 §4.3 "list, restore and download see only saved rows without a hold"). The restore POST refuses held rows itself, so restore is safe; the download rule is B-108a's to decide.
- R2 (pre-existing, validation handler kept as the task says): an **extra key** in a body is echoed as the `loc` ("<key>: Extra inputs are not permitted"). A client that put S as a key NAME would see it echoed. The CLI and aba.py never do; a malformed `s_b64` VALUE is never echoed (tested). Not changed: the task says keep the handler.
- R3: if the job insert fails after `tickets.write` succeeded (DB error inside the transaction), the ticket stays until the sweeper removes it (<= 5 min); a retry within that window makes the engine see two tickets (`ticket:ambiguous`, both removed) and that job fails; the next retry works. tickets.py has no remove-one API and is not in FILES.
- R4: `tickets.write` also runs `require_safe_swap()`; the endpoint calls it once more before decoding S (task order). Both are cheap.
- R5: the engine re-checks every condition when it runs the job (engine.py:789), so the API checks are a fast, clear refusal, not the only guard.
