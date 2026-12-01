#!/usr/bin/env python3
"""readback.py - is the board as the snapshot's profile says, after a restore? (B-114-tools;
design v1.1 section 10.2). Read-only. Two parts (scripts/acceptance/README.md):

  collect   on the board, before and after the restore. Python 3.10 stdlib only. Prints one
            JSON line: each PCI function's id, driver and sriov_numvfs, and the hugepage counts.
                python3 -I readback.py collect > before.json
  compare   on the controller: --hdr (the snapshot's hdr.json), --before, --after, --host-vars.

What must hold (Q-REPLAY and the B-111 rules):
  * a device whose role the use case replays: the profile's address, live id and driver;
  * every other device in the profile: exactly as before the restore;
  * every unsafe device (by role, id or driver, before or after): exactly as before. Finding
    no unsafe device at all is a failure, not a pass;
  * sriov_numvfs of every function: as before (VF counts are recorded, never replayed);
  * the same hugepage sizes as the profile, each with its count.
compare prints counts, role names, page sizes and fixed codes only. Exit 0 when everything
holds, 1 otherwise.
"""
import argparse
import json
import os
import re
import sys

FORMAT = "daolab-readback/1"
BDF_RE = re.compile(r"[0-9a-f]{4}:[0-9a-f]{2}:[01][0-9a-f]\.[0-7]")
HEX_RE = re.compile(r"0x([0-9a-f]{4})")
POOL_RE = re.compile(r"hugepages-([1-9][0-9]{0,9})kB")
SIZE_RE = re.compile(r"[1-9][0-9]{0,9}")
MAX_JSON = 4 << 20
# daolab-profile.py's own lists; the inventory's can only add to them
UNSAFE_ROLES = ("sdp_pf", "pem")
UNSAFE_IDS = ("177d:a065", "177d:a06c")
UNSAFE_DRIVERS = ("rvu_af",)


# ---- collect (on the board) -----------------------------------------------------------------------

def read_text(path):
    with open(path, encoding="ascii") as fh:
        return fh.read(256).strip()


def collect(sysfs):
    devices, hugepages = {}, {}
    top = os.path.join(sysfs, "bus/pci/devices")
    for bdf in sorted(os.listdir(top)):
        if not BDF_RE.fullmatch(bdf):
            continue
        dev = os.path.join(top, bdf)
        vendor, device = (HEX_RE.fullmatch(read_text(os.path.join(dev, n)))
                          for n in ("vendor", "device"))
        driver, numvfs = "", 0
        if os.path.lexists(os.path.join(dev, "driver")):
            driver = os.path.basename(os.readlink(os.path.join(dev, "driver")))
        if os.path.exists(os.path.join(dev, "sriov_numvfs")):
            numvfs = int(read_text(os.path.join(dev, "sriov_numvfs")))
        devices[bdf] = {"id": f"{vendor.group(1)}:{device.group(1)}", "driver": driver,
                        "numvfs": numvfs}
    top = os.path.join(sysfs, "kernel/mm/hugepages")
    for pool in sorted(os.listdir(top)):
        size = POOL_RE.fullmatch(pool)
        if size:
            hugepages[size.group(1)] = int(read_text(os.path.join(top, pool, "nr_hugepages")))
    return {"format": FORMAT, "devices": devices, "hugepages": hugepages}


# ---- compare (on the controller) ------------------------------------------------------------------

class Report:
    def __init__(self):
        self.replayed = self.kept = self.unsafe = self.hugepages = 0
        self.problems = []


def _count(n):
    return type(n) is int and n >= 0


def state_ok(doc):
    if not isinstance(doc, dict) or set(doc) != {"format", "devices", "hugepages"} \
            or doc["format"] != FORMAT or not isinstance(doc["devices"], dict) \
            or not isinstance(doc["hugepages"], dict):
        return False
    return all(BDF_RE.fullmatch(b) and isinstance(d, dict)
               and set(d) == {"id", "driver", "numvfs"} and isinstance(d["id"], str)
               and isinstance(d["driver"], str) and _count(d["numvfs"])
               for b, d in doc["devices"].items()) and \
        all(SIZE_RE.fullmatch(size) and _count(n) for size, n in doc["hugepages"].items())


def host_vars_ok(v):
    return (isinstance(v, dict) and isinstance(v.get("bdf"), dict)
            and all(isinstance(v.get(k, []), list)
                    for k in ("unsafe_roles", "unsafe_ids", "unsafe_drivers"))
            and isinstance(v.get("replay_roles"), dict))


def compare(hdr, before, after, host_vars):
    from aba import REPO, ToolError
    if REPO not in sys.path:
        sys.path.insert(0, REPO)
    from service import snapshots
    profile = hdr.get("profile") if isinstance(hdr, dict) else None
    if not snapshots.profile_ok(profile):
        raise ToolError("hdr.json has no valid profile: there is nothing to compare")
    if not state_ok(before) or not state_ok(after):
        raise ToolError("--before or --after is not a collect output")
    if not host_vars_ok(host_vars):
        raise ToolError("--host-vars: bdf, unsafe_* or replay_roles is missing or odd")
    r = Report()
    b, a, roles = before["devices"], after["devices"], host_vars["bdf"]
    unsafe_roles, unsafe_ids, unsafe_drivers = (
        set(builtin) | set(host_vars.get(key, [])) for builtin, key in (
            (UNSAFE_ROLES, "unsafe_roles"), (UNSAFE_IDS, "unsafe_ids"),
            (UNSAFE_DRIVERS, "unsafe_drivers")))
    replayed = set(host_vars["replay_roles"].get(profile["usecase"]) or []) - unsafe_roles

    for d in profile["devices"]:
        role, bdf = d["role"], d["bdf"]
        live = a.get(bdf)
        if role in replayed:
            r.replayed += 1
            if roles.get(role) != bdf or live is None or \
                    (live["id"], live["driver"]) != (d["id"], d["driver"]):
                r.problems.append(f"driver:{role}")
        else:
            r.kept += 1
            if live is None or live != b.get(bdf):
                r.problems.append(f"changed:{role}")

    names = {roles[x]: x for x in sorted(unsafe_roles) if isinstance(roles.get(x), str)}
    for bdf in sorted(set(b) | set(a)):
        seen = [x for x in (b.get(bdf), a.get(bdf)) if x is not None]
        if bdf in names or any(x["id"] in unsafe_ids or x["driver"] in unsafe_drivers
                               for x in seen):
            r.unsafe += 1
            if b.get(bdf) != a.get(bdf):
                r.problems.append(f"unsafe:{names.get(bdf, 'by_id_or_driver')}")
    if not r.unsafe:
        r.problems.append("unsafe:none_found")

    vfs = sum(1 for x in set(b) & set(a) if b[x]["numvfs"] != a[x]["numvfs"])
    if vfs:
        r.problems.append(f"numvfs:{vfs}")

    for size in sorted(set(profile["hugepages"]) | set(after["hugepages"]), key=int):
        r.hugepages += 1
        if profile["hugepages"].get(size) != after["hugepages"].get(size):
            r.problems.append(f"hugepages:{size}")
    return r


def load_json(path, what):
    from aba import ToolError
    try:
        with open(path, "rb") as fh:
            data = fh.read(MAX_JSON + 1)
        if len(data) > MAX_JSON:
            raise ValueError
        return json.loads(data)
    except (OSError, ValueError, RecursionError):
        raise ToolError(f"{what}: can't be read as JSON") from None


def run_compare(args):
    import yaml
    from aba import ToolError
    try:
        with open(args.host_vars, encoding="utf-8") as fh:
            host_vars = yaml.safe_load(fh)
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        raise ToolError("--host-vars: can't be read as YAML") from None
    r = compare(load_json(args.hdr, "--hdr"), load_json(args.before, "--before"),
                load_json(args.after, "--after"), host_vars)
    print(f"replayed={r.replayed} kept={r.kept} unsafe={r.unsafe} hugepage_sizes={r.hugepages} "
          f"problems={len(r.problems)}")
    if r.problems:
        raise ToolError(" ".join(r.problems))
    print("readback: PASS")


def main(argv=None):
    p = argparse.ArgumentParser(description="Board readback after a restore (see README.md).")
    sub = p.add_subparsers(dest="action", required=True)
    c = sub.add_parser("collect", help="on the board, read-only")
    c.add_argument("--sysfs", default="/sys")
    m = sub.add_parser("compare", help="on the controller")
    for name in ("hdr", "before", "after", "host-vars"):
        m.add_argument(f"--{name}", required=True)
    args = p.parse_args(argv)
    if args.action == "compare":
        from aba import run_tool
        return run_tool(lambda: run_compare(args))
    try:
        doc = collect(args.sysfs)
    except Exception:                                  # noqa: BLE001 - a fixed line only
        print("collect: failed")
        return 1
    print(json.dumps(doc, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
