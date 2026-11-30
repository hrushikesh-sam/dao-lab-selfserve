"""B-112a: the controller side of the tripwire (design v1.1 §3; task list Q-BASELINE).

The authoritative baseline lives on the controller: the DPU's copy is not trusted, because the
user was root during the slot. This module loads and verifies a baseline, parses the checker's
output (playbooks/files/daolab-tripwire.py) and builds synthetic baselines from its collect mode.
The engine calls it after every verify_clean (B-112b-2).

  read_baseline(dir, hw_class) -> Baseline | None the hw_class's baseline in settings.tripwire_dir,
                                                  with the exact bytes the checker is sent
  write_next(baseline, doc)                       replace a SYNTHETIC baseline by the next version,
                                                  keeping the old one
  load_baseline(path, hw_class) -> (doc, sha256)  the closed daolab-tripwire/1 format; the sha256
                                                  is of the exact file bytes
  check_items(rc, stdout) -> [residue items]      a check run's answer (parse_output + its rc)
  collect_text(rc, stdout) -> str                 a collect run's answer, for build_baseline
  parse_output(text) -> [residue items]           "tripwire:<class>:<count>", [] for "tripwire:ok"
  build_baseline(collect_json, hw_class, version, ignore) -> doc

Every refusal is a TripwireError with a fixed code and nothing else: never the raw text, a path
or a chained exception, so a log or audit row can't carry what the checker or a file held.
The validation rules are the checker's own (it is stdlib-only, so they are written twice; the
tests check that both refuse the same baselines).
"""
import hashlib
import json
import os
import re
import stat
import tempfile
from dataclasses import dataclass

from .catalog import KEBAB

FORMAT = "daolab-tripwire/1"
COLLECT_FORMAT = "daolab-tripwire-collect/1"
CLASSES = ("identity", "sudo", "ssh", "sched", "boot", "bin", "kmod", "mount", "proc", "tmp",
           "daolab")
CHECKER_ERRORS = ("bad_input", "bad_baseline", "internal")
MAX_BYTES = 16 * 1024 * 1024          # the checker's input limit
MAX_GLOBS = 256
MAX_GLOB_LEN = 256
MAX_HW_CLASS = 128
MAX_INT_DIGITS = 18
HEX = re.compile(r"[0-9a-f]{64}")
COUNT = re.compile(r"[1-9][0-9]{0,8}")
BASELINE_KEYS = ("format", "version", "hw_class", "classes")
ENTRY_KEYS = ("fingerprints", "ignore")


class TripwireError(Exception):
    """A refused baseline or checker output. `code` is one of:
    loader/builder: unreadable, bad_format, unknown_key, missing_key, bad_class, bad_version,
                    bad_hw_class, hw_class_mismatch, bad_hex, duplicate, bad_glob;
    parser:         bad_output, or the checker's own bad_input, bad_baseline, internal;
    write_next:     production, changed, version_kept, bad_version, write_failed (or a loader code);
    the runner:     stage_failed."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


_BAD = object()


def _no_duplicates(pairs):
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate key")
    return dict(pairs)


def _no_constant(name):
    raise ValueError("not JSON")


def _small_int(text):
    if len(text.lstrip("-")) > MAX_INT_DIGITS:
        raise ValueError("too many digits")
    return int(text)


def _loads(data) -> object:
    """Strict JSON (UTF-8, no duplicate keys, no NaN/Infinity, no huge ints) or _BAD. Callers
    raise outside the except block, so no TripwireError ever chains the parser's error (which
    holds the document)."""
    if isinstance(data, str):
        text = data
    elif isinstance(data, bytes):
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return _BAD
    else:
        return _BAD
    try:
        return json.loads(text, object_pairs_hook=_no_duplicates, parse_constant=_no_constant,
                          parse_int=_small_int)
    except (ValueError, RecursionError):
        return _BAD


def _hw_class_ok(value) -> bool:
    # fullmatch, not match: KEBAB ends in `$`, which also matches before a trailing newline
    return isinstance(value, str) and 0 < len(value) <= MAX_HW_CLASS and \
        KEBAB.fullmatch(value) is not None


def _version_ok(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def _check_keys(obj: dict, keys: tuple) -> str | None:
    if not set(obj) <= set(keys):
        return "unknown_key"
    if set(obj) != set(keys):
        return "missing_key"
    return None


def _fingerprints_code(values) -> str | None:
    if not isinstance(values, list) or \
            not all(isinstance(v, str) and HEX.fullmatch(v) for v in values):
        return "bad_hex"
    return "duplicate" if len(set(values)) != len(values) else None


def _globs_code(values) -> str | None:
    if not isinstance(values, list) or len(values) > MAX_GLOBS or \
            not all(isinstance(g, str) and 0 < len(g) <= MAX_GLOB_LEN and not g.startswith("/")
                    and not any(c in g for c in "\x00\n\r") for g in values):
        return "bad_glob"
    return "duplicate" if len(set(values)) != len(values) else None


def _classes_code(classes, entry_keys: tuple) -> str | None:
    """The `classes` object: exactly the 11 names, each entry exactly `entry_keys`."""
    if not isinstance(classes, dict) or not set(classes) <= set(CLASSES):
        return "bad_class"
    if set(classes) != set(CLASSES):
        return "missing_key"
    for cls in CLASSES:
        entry = classes[cls]
        if not isinstance(entry, dict):
            return "bad_class"
        code = _check_keys(entry, entry_keys) or _fingerprints_code(entry["fingerprints"])
        if code is None and "ignore" in entry_keys:
            code = _globs_code(entry["ignore"])
        if code:
            return code
    return None


def _baseline_code(doc, hw_class: str) -> str | None:
    if not isinstance(doc, dict) or doc.get("format") != FORMAT:
        return "bad_format"
    code = _check_keys(doc, BASELINE_KEYS)
    if code:
        return code
    if not _version_ok(doc["version"]):
        return "bad_version"
    if not _hw_class_ok(doc["hw_class"]):
        return "bad_hw_class"
    if doc["hw_class"] != hw_class:
        return "hw_class_mismatch"
    return _classes_code(doc["classes"], ENTRY_KEYS)


def _load(path: str, hw_class: str) -> tuple[dict, bytes]:
    """The baseline at `path` for `hw_class`, and the exact bytes that were checked."""
    if not _hw_class_ok(hw_class):
        raise TripwireError("bad_hw_class")
    data = None
    try:
        with open(path, "rb") as fh:
            data = fh.read(MAX_BYTES + 1)
    except OSError:
        pass
    if data is None:
        raise TripwireError("unreadable")
    doc = _loads(data) if len(data) <= MAX_BYTES else _BAD
    if doc is _BAD:
        raise TripwireError("bad_format")
    code = _baseline_code(doc, hw_class)
    if code:
        raise TripwireError(code)
    return doc, data


def load_baseline(path: str, hw_class: str) -> tuple[dict, str]:
    """The baseline at `path` for `hw_class`, and the sha256 hex of the file's exact bytes."""
    doc, data = _load(path, hw_class)
    return doc, hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class Baseline:
    """One baseline as read once: `data` is what was checked and what the checker is sent."""
    path: str
    kind: str                         # "production" | "synthetic"
    doc: dict
    data: bytes

    @property
    def version(self) -> int:
        return self.doc["version"]

    @property
    def hw_class(self) -> str:
        return self.doc["hw_class"]

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()


def _production_path(directory: str, hw_class: str) -> str:
    return os.path.join(directory, f"{hw_class}.json")


def _synthetic_path(directory: str, hw_class: str) -> str:
    return os.path.join(directory, f"synthetic-{hw_class}.json")


def _exists(path: str) -> bool:
    """Only a path that is certainly absent is absent: one that can't be looked at (or is a
    dangling link) must not read as "no baseline", which would skip the check."""
    denied = False
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        denied = True
    if denied:
        raise TripwireError("unreadable")
    return True


def read_baseline(directory: str, hw_class: str | None) -> Baseline | None:
    """The hw_class's baseline, or None when there is none. The file name says which kind it is
    (the format has no such field): <hw_class>.json is production, synthetic-<hw_class>.json is
    synthetic, and production wins. A baseline that is there but can't be used is a
    TripwireError, never None. A class that is not kebab-case can't name a file: None."""
    if not _hw_class_ok(hw_class):
        return None
    for kind, path in (("production", _production_path(directory, hw_class)),
                       ("synthetic", _synthetic_path(directory, hw_class))):
        if _exists(path):
            doc, data = _load(path, hw_class)
            return Baseline(path, kind, doc, data)
    return None


def ignore_of(doc: dict) -> dict:
    return {cls: list(doc["classes"][cls]["ignore"]) for cls in CLASSES}


def collect_input(doc: dict) -> bytes:
    """The collect run's input: the baseline's own ignore globs (build_baseline needs the same)."""
    return json.dumps({"format": COLLECT_FORMAT, "ignore": ignore_of(doc)}).encode("ascii")


def diff_items(old: dict, new: dict) -> list[str]:
    """What the checker would report for a board that looks like `new`, checked against `old`."""
    counts = ((cls, len(set(old["classes"][cls]["fingerprints"])
                        ^ set(new["classes"][cls]["fingerprints"]))) for cls in CLASSES)
    return [f"tripwire:{cls}:{n}" for cls, n in counts if n]


def _temp_copy(directory: str, data: bytes, mode: int) -> str:
    """`data` in a new file in `directory`, on disk (fsync), ready to be linked or renamed."""
    fd, tmp = tempfile.mkstemp(prefix=".daolab-tripwire-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fchmod(fh.fileno(), mode)
            os.fsync(fh.fileno())
    except BaseException:
        os.unlink(tmp)
        raise
    return tmp


def _keep(base: Baseline, directory: str, mode: int) -> None:
    """Version N under its own name. os.link never replaces a file; one that is already there
    (an earlier write that failed after this step) must hold the same bytes."""
    kept = os.path.join(directory, f"synthetic-{base.hw_class}.v{base.version}.json")
    tmp = _temp_copy(directory, base.data, mode)
    try:
        os.link(tmp, kept)
        return
    except FileExistsError:
        pass
    finally:
        os.unlink(tmp)
    with open(kept, "rb") as fh:
        same = fh.read(MAX_BYTES + 1) == base.data
    if not same:
        raise TripwireError("version_kept")


def _write_next(base: Baseline, data: bytes) -> None:
    directory = os.path.dirname(base.path)
    with open(base.path, "rb") as fh:
        current = fh.read(MAX_BYTES + 1)
        mode = stat.S_IMODE(os.fstat(fh.fileno()).st_mode)
    if current != base.data:
        raise TripwireError("changed")
    _keep(base, directory, mode)
    tmp = _temp_copy(directory, data, mode)
    try:
        os.replace(tmp, base.path)
    except BaseException:
        os.unlink(tmp)
        raise
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_next(base: Baseline, doc: dict) -> None:
    """Replace the synthetic baseline `base` by `doc`, its next version: version N is kept as
    synthetic-<hw_class>.v<N>.json, then N+1 takes its place with os.replace. Refused for a
    production baseline, and when the file is no longer the one that was read."""
    if base.kind != "synthetic" or \
            _exists(_production_path(os.path.dirname(base.path), base.hw_class)):
        raise TripwireError("production")
    code = _baseline_code(doc, base.hw_class)
    if code is None and doc["version"] != base.version + 1:
        code = "bad_version"
    if code:
        raise TripwireError(code)
    data = (json.dumps(doc, indent=2) + "\n").encode("ascii")
    if len(data) > MAX_BYTES:                       # neither the loader nor the checker reads it
        raise TripwireError("bad_format")
    failed = False
    try:
        _write_next(base, data)
    except OSError:
        failed = True
    if failed:                                      # outside the handler: no path is chained
        raise TripwireError("write_failed")


def parse_output(text: str) -> list[str]:
    """The checker's stdout -> residue items "tripwire:<class>:<count>" ([] when clean).
    Anything but exactly that contract is refused; an error line raises its own code."""
    if not isinstance(text, str):
        raise TripwireError("bad_output")
    body = text[:-1] if text.endswith("\n") else text
    lines = body.split("\n")
    if lines == ["tripwire:ok"]:
        return []
    if len(lines) == 1 and body.startswith("tripwire:error:"):
        code = body[len("tripwire:error:"):]
        raise TripwireError(code if code in CHECKER_ERRORS else "bad_output")
    items, last = [], -1
    for line in lines:
        parts = line.split(":")
        ok = len(parts) == 3 and parts[0] == "tripwire" and parts[1] in CLASSES and \
            COUNT.fullmatch(parts[2]) is not None
        if not ok or CLASSES.index(parts[1]) <= last:
            raise TripwireError("bad_output")
        last = CLASSES.index(parts[1])
        items.append(line)
    return items


def _answer(rc: int, stdout: bytes) -> str:
    text = None
    if isinstance(stdout, bytes) and len(stdout) <= MAX_BYTES and stdout.isascii():
        text = stdout.decode("ascii")
    if text is None:
        raise TripwireError("bad_output")
    if text.startswith("tripwire:error:"):
        parse_output(text)                          # raises the checker's own code
    if rc != 0:
        raise TripwireError("bad_output")
    return text


def check_items(rc: int, stdout: bytes) -> list[str]:
    """A check run's residue items. Only rc 0 with exactly the contract's output is a result."""
    return parse_output(_answer(rc, stdout))


def collect_text(rc: int, stdout: bytes) -> str:
    """A collect run's line for build_baseline, which checks its contents."""
    return _answer(rc, stdout)


def build_baseline(collect_json: str | bytes, hw_class: str, version: int,
                   ignore: dict | None) -> dict:
    """A baseline from the checker's collect-mode line. The collect run must have used the same
    `ignore` globs: an entry the checker skips must not be in the baseline either, or it counts
    as removed on every check."""
    doc = _loads(collect_json)
    if not isinstance(doc, dict):
        raise TripwireError("bad_format")
    code = _check_keys(doc, ("classes",)) or _classes_code(doc["classes"], ("fingerprints",))
    if code:
        raise TripwireError(code)
    if not _hw_class_ok(hw_class):
        raise TripwireError("bad_hw_class")
    if not _version_ok(version):
        raise TripwireError("bad_version")
    ignore = {} if ignore is None else ignore
    if not isinstance(ignore, dict) or not set(ignore) <= set(CLASSES):
        raise TripwireError("bad_class")
    for globs in ignore.values():
        code = _globs_code(globs)
        if code:
            raise TripwireError(code)
    out = {"format": FORMAT, "version": version, "hw_class": hw_class,
           "classes": {cls: {"fingerprints": sorted(doc["classes"][cls]["fingerprints"]),
                             "ignore": list(ignore.get(cls, []))} for cls in CLASSES}}
    code = _baseline_code(out, hw_class)            # the same rules load_baseline applies
    if code:
        raise TripwireError(code)
    return out
