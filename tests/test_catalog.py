"""daolab sync validation and mirroring — plan/01-domain-model.md rules."""
import os
import sqlite3

import pytest

from service import catalog, models
from tests.conftest import T, mk_res

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UC_DIR = os.path.join(REPO, "usecases")
ST_DIR = os.path.join(REPO, "setups")
INV = os.path.join(REPO, "inventory", "hosts.yml")


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:", isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    models.init_db(c)
    catalog.seed_usecases(c)
    yield c
    c.close()


def test_sync_happy_path(conn):
    catalog.sync(conn, UC_DIR, ST_DIR, INV)
    setup = models.setup_by_name(conn, "tb-01")
    assert models.from_json(setup["capabilities"]) == ["e810", "mlip", "octeon-cn106", "sdp", "wire"]
    uc = models.usecase_by_name(conn, "tls-proxy-nginx")
    assert uc["yaml_path"] and uc["variant"] == "separate-backend"
    assert uc["description"]                              # seeded description preserved
    members = models.setup_members(conn, setup["id"])
    assert {m["name"]: m["kind"] for m in members} == {"dpu-01": "dpu", "tg-01": "nic"}
    assert all(m["hw_class"] is None for m in members)    # sync never writes hw_class


def test_sync_idempotent_preserves_hw_class(conn):
    catalog.sync(conn, UC_DIR, ST_DIR, INV)
    setup = models.setup_by_name(conn, "tb-01")
    dpu = conn.execute("SELECT id FROM resources WHERE setup_id=? AND name='dpu-01'",
                       (setup["id"],)).fetchone()
    models.update(conn, "resources", dpu["id"], {"hw_class": "sdp-pf1-vf8"})
    catalog.sync(conn, UC_DIR, ST_DIR, INV)
    dpu = conn.execute("SELECT hw_class FROM resources WHERE id=?", (dpu["id"],)).fetchone()
    assert dpu["hw_class"] == "sdp-pf1-vf8"               # engine-owned column preserved


def test_validation_errors_all_or_nothing(conn, tmp_path):
    bad = tmp_path / "usecases"
    bad.mkdir()
    (bad / "broken.yml").write_text(
        "name: broken\nvariant: v1\nrequires: []\nroles: {}\n"
        "verify: {from: x, cmd: c, expect: e}\nsurprise: 1\n")
    with pytest.raises(catalog.SyncError) as e:
        catalog.sync(conn, str(bad), ST_DIR, INV)
    text = "\n".join(e.value.errors)
    assert "requires" in text and "surprise" in text and "roles" in text
    assert models.setup_by_name(conn, "tb-01") is None  # nothing written


def test_unknown_host_rejected(conn, tmp_path):
    st = tmp_path / "setups"
    st.mkdir()
    (st / "setup-02.yml").write_text(
        "name: setup-02\npool: lab-1\n"
        "members:\n  n1: {kind: compute, capabilities: [], host: ghost-xcp}\n"
        "diagram: |\n  graph LR\n    a --> b\n")
    with pytest.raises(catalog.SyncError) as e:
        catalog.sync(conn, UC_DIR, str(st), INV)
    assert "ghost-xcp" in "\n".join(e.value.errors)


def test_removal_blocked_by_active_reservation(conn, tmp_path):
    catalog.sync(conn, UC_DIR, ST_DIR, INV)
    models.insert(conn, "users", {"username": "u1", "token_hash": "h", "ssh_pubkey": "k"})
    setup = models.setup_by_name(conn, "tb-01")
    uc = models.usecase_by_name(conn, "tls-proxy-nginx")
    mk_res(conn, setup["id"], uc["id"], T(10), T(12))
    empty = tmp_path / "none"
    empty.mkdir()
    with pytest.raises(catalog.SyncError) as e:
        catalog.sync(conn, str(empty), str(empty), INV)
    assert "removal blocked" in "\n".join(e.value.errors)
    assert models.setup_by_name(conn, "tb-01") is not None   # rolled back


def test_health_rules_loaded():
    ucs, errors = catalog.load_usecases(UC_DIR)
    assert errors == []
    vpp = next(u for u in ucs if u["name"] == "vpp")
    names = [r["name"] for r in vpp["health"]]
    assert names == ["vms_up", "ssh_reachable", "dpu_app", "datapath"]
    assert all("$RID" in r["promql"] for r in vpp["health"])
    assert [r.get("severity") for r in vpp["health"]] == [None, None, None, "degraded"]


def test_sync_stores_health_rules_on_the_usecase(conn):
    """B-64 follow-up (migration v8): the validated rules are persisted, so the API and the
    engine evaluate them without reading YAML."""
    catalog.sync(conn, UC_DIR, ST_DIR, INV)
    rules = models.from_json(models.usecase_by_name(conn, "vpp")["health"])
    assert [r["name"] for r in rules] == ["vms_up", "ssh_reachable", "dpu_app", "datapath"]
    assert rules[-1]["severity"] == "degraded"
    assert models.from_json(models.usecase_by_name(conn, "diy")["health"]) == []


def test_malformed_health_rule_rejected(conn, tmp_path):
    bad = tmp_path / "usecases"
    bad.mkdir()
    (bad / "hbroken.yml").write_text(
        "name: hbroken\nvariant: v1\nrequires: [wire]\n"
        "roles: {r1: {on: dpu, app: a}}\n"
        "verify: {from: r1, cmd: c, expect: e}\n"
        "health:\n"
        "  - {name: nolid, promql: 'up', expect: '== 1'}\n"
        "  - {name: badop, promql: 'up{$RID}', expect: 'maybe'}\n"
        "  - {name: badsev, promql: 'up{$RID}', expect: '> 0', severity: warn}\n")
    with pytest.raises(catalog.SyncError) as e:
        catalog.sync(conn, str(bad), ST_DIR, INV)
    text = "\n".join(e.value.errors)
    assert "hbroken.yml" in text                    # file
    assert "health.nolid.promql" in text and "$RID" in text   # rule name + problem
    assert "health.badop.expect" in text
    assert "health.badsev.severity" in text


# ---- B-43: IP pool from DAOLAB_IP_POOL --------------------------------------

def test_sync_loads_ip_pool(conn):
    from service import config
    assert config.settings.ip_pool == "10.68.1.0-10.68.2.200"     # the lab's VM range
    catalog.sync(conn, UC_DIR, ST_DIR, INV)
    pool = models.ip_pool_by_name(conn, catalog.DEFAULT_IP_POOL)
    assert pool["range_start"] == "10.68.1.0" and pool["range_end"] == "10.68.2.200"
    catalog.sync(conn, UC_DIR, ST_DIR, INV)                        # idempotent
    assert len(models.list_ip_pools(conn)) == 1


def test_sync_shrinks_range_but_keeps_live_leases(conn, monkeypatch):
    import dataclasses
    from service import config
    catalog.sync(conn, UC_DIR, ST_DIR, INV)
    models.insert(conn, "users", {"username": "u1", "token_hash": "h", "ssh_pubkey": "k"})
    setup = models.setup_by_name(conn, "tb-01")
    uc = models.usecase_by_name(conn, "tls-proxy-nginx")
    rid = mk_res(conn, setup["id"], uc["id"], T(10), T(12))
    pool = models.ip_pool_by_name(conn, catalog.DEFAULT_IP_POOL)
    models.insert(conn, "ip_leases", {"pool_id": pool["id"], "ip": "10.30.0.199",
                                      "reservation_id": rid, "role": "backend",
                                      "state": "leased"})
    monkeypatch.setattr(config, "settings", dataclasses.replace(
        config.settings, ip_pool="10.30.0.100-10.30.0.150"))     # shrink past the lease
    catalog.sync(conn, UC_DIR, ST_DIR, INV)
    pool = models.ip_pool_by_name(conn, catalog.DEFAULT_IP_POOL)
    assert pool["range_end"] == "10.30.0.150"                    # range updated
    assert [lease["ip"] for lease in models.live_leases(conn, pool["id"])] == ["10.30.0.199"]


def test_bad_ip_pool_rejected(conn, monkeypatch):
    import dataclasses
    from service import config
    monkeypatch.setattr(config, "settings",
                        dataclasses.replace(config.settings, ip_pool="not-a-range"))
    with pytest.raises(catalog.SyncError) as e:
        catalog.sync(conn, UC_DIR, ST_DIR, INV)
    assert "DAOLAB_IP_POOL" in "\n".join(e.value.errors)
    assert models.list_ip_pools(conn) == []                      # rolled back
    monkeypatch.setattr(config, "settings", dataclasses.replace(
        config.settings, ip_pool="10.30.0.199-10.30.0.100"))     # reversed
    with pytest.raises(catalog.SyncError) as e:
        catalog.sync(conn, UC_DIR, ST_DIR, INV)
    assert "after end" in "\n".join(e.value.errors)


# ---- B-95 (mistakes.md I9, P2): parsed verify checks, httpcheck targets ---------------------

def _uc(tmp_path, body):
    d = tmp_path / "usecases"
    d.mkdir(exist_ok=True)
    (d / "b95.yml").write_text("name: b95\nvariant: v1\nrequires: [wire]\n" + body)
    return catalog.load_usecases(str(d))


def test_verify_match_with_numeric_checks_loads(tmp_path):
    ucs, errors = _uc(tmp_path,
        "roles: {r1: {on: dpu, app: a}, c: {on: tg_host, vm: t, connect: e810-vf,"
        " httpcheck: ['https://{r1_ip}/']}}\n"
        "verify: {from: c, cmd: 'h2load https://{r1_ip}/', match: '(?P<ok>\\d+) succeeded, (?P<bad>\\d+) failed',"
        " expect: {ok: '== 1000', bad: '== 0'}}\n")
    assert errors == []
    assert ucs[0]["verify"]["expect"] == {"ok": "== 1000", "bad": "== 0"}
    assert ucs[0]["roles"]["c"]["httpcheck"] == ["https://{r1_ip}/"]


@pytest.mark.parametrize("verify,needle", [
    ("{from: r1, cmd: c, match: '(unclosed', expect: {x: '== 1'}}", "verify.match: not a regex"),
    ("{from: r1, cmd: c, match: '\\d+ ok', expect: {x: '== 1'}}", "needs at least one named group"),
    ("{from: r1, cmd: c, match: '(?P<n>\\d+)', expect: '== 1'}", "a map of group"),
    ("{from: r1, cmd: c, match: '(?P<n>\\d+)', expect: {m: '== 1'}}", "verify.expect.m: no group"),
    ("{from: r1, cmd: c, match: '(?P<n>\\d+)', expect: {n: 'lots'}}", "verify.expect.n: must be"),
    ("{from: r1, cmd: c, expect: {n: '== 1'}}", "verify.expect: a non-empty string"),
])
def test_bad_verify_checks_are_named(tmp_path, verify, needle):
    _, errors = _uc(tmp_path, "roles: {r1: {on: dpu, app: a}}\nverify: " + verify + "\n")
    assert any(needle in e for e in errors), errors


@pytest.mark.parametrize("role,needle", [
    ("{on: dpu, app: a, httpcheck: ['https://x/']}", "httpcheck: only on VM roles"),
    ("{on: tg_host, vm: t, connect: e810-vf, httpcheck: 'https://x/'}", "a non-empty list of http(s) URLs"),
    ("{on: tg_host, vm: t, connect: e810-vf, httpcheck: ['ftp://x/']}", "a non-empty list of http(s) URLs"),
    ("{on: tg_host, vm: t, connect: e810-vf, httpcheck: ['https://{nope_ip}/']}", "{nope_ip} names no role"),
])
def test_bad_httpcheck_is_named(tmp_path, role, needle):
    _, errors = _uc(tmp_path, f"roles: {{r1: {role}}}\nverify: {{from: r1, cmd: c, expect: e}}\n")
    assert any(needle in e for e in errors), errors


def test_shipped_usecases_use_parsed_verify_checks():
    """B-95: every shipped use case checks parsed numbers, never a bare substring."""
    ucs, errors = catalog.load_usecases(UC_DIR)
    assert errors == []
    for uc in ucs:
        assert uc["verify"].get("match") and isinstance(uc["verify"]["expect"], dict), uc["name"]
    tls = next(u for u in ucs if u["name"] == "tls-proxy-nginx")
    assert tls["roles"]["client"]["httpcheck"] == ["https://{proxy_ip}/test/1KB.html"]
    assert any('http_status_class="2xx"' in r["promql"] for r in tls["health"])


# ---- tls-proxy-nginx-host: the TLS proxy in a VM, software TLS (no DPU app) ----------------

def test_the_shipped_use_cases_load_with_the_host_mode_tls_proxy():
    """Host mode: the same three roles and the same verify as the DPU mode, every role a VM on
    the traffic generator's host, and no rule that reads the DPU's nginx exporter."""
    ucs, errors = catalog.load_usecases(UC_DIR)
    assert errors == []
    by_name = {u["name"]: u for u in ucs}
    host, dpu = by_name["tls-proxy-nginx-host"], by_name["tls-proxy-nginx"]
    assert set(host["roles"]) == {"proxy", "backend", "client"}
    assert all(spec["on"] == "tg_host" and spec["vm"] for spec in host["roles"].values())
    assert host["roles"]["proxy"]["install"] == ["tls-proxy"]
    assert host["roles"]["proxy"]["upstream"] == "backend"
    assert host["roles"]["proxy"]["connect"] == "e810-vf"
    assert host["roles"]["backend"] == dpu["roles"]["backend"]
    assert host["roles"]["client"] == dpu["roles"]["client"]
    assert host["verify"] == dpu["verify"]
    assert (host["variant"], host["requires"], host["hw_class"]) == \
        ("host-openssl", ["e810"], dpu["hw_class"])
    rules = {r["name"]: r for r in host["health"]}
    assert list(rules) == ["vms_up", "ssh_reachable", "https_ok"]
    assert "backend_up" not in rules
    dpu_rules = {r["name"]: r for r in dpu["health"]}
    assert all(rules[n] == dpu_rules[n] for n in rules)
    assert 'http_status_class="2xx"' in rules["https_ok"]["promql"]


def test_sync_seeds_the_host_mode_tls_proxy_with_its_doc_page(conn):
    catalog.sync(conn, UC_DIR, ST_DIR, INV)
    uc = models.usecase_by_name(conn, "tls-proxy-nginx-host")
    assert uc["yaml_path"] and uc["variant"] == "host-openssl"
    assert uc["description"] == ("NGINX TLS termination proxy in a host VM, software TLS (no DPU), "
                                 "the baseline for tls-proxy-nginx")
    assert uc["doc_url"] == models.usecase_by_name(conn, "tls-proxy-nginx")["doc_url"]
    assert uc["doc_summary"]
    # the seed list mirrors the root README's use-case table
    with open(os.path.join(REPO, "README.md"), encoding="utf-8") as fh:
        readme = fh.read()
    assert "| **tls-proxy-nginx-host** |" in readme


# ---- AUD-11: an on: dpu role's app is a plain name and a directory under playbooks/apps/ -------

def _app_uc(tmp_path, app):
    d = tmp_path / "usecases"
    d.mkdir(exist_ok=True)
    (d / "appname.yml").write_text(
        "name: appname\nvariant: v1\nrequires: [wire]\n"
        f"roles: {{r1: {{on: dpu, app: {app}}}}}\n"
        "verify: {from: r1, cmd: c, match: '(?P<n>\\d+)', expect: {n: '== 1'}}\n")
    return str(d)


def _playbooks(tmp_path, *apps):
    books = tmp_path / "playbooks"
    for app in apps:
        (books / "apps" / app).mkdir(parents=True)
    (books / "apps").mkdir(parents=True, exist_ok=True)
    return str(books)


@pytest.mark.parametrize("app", ["'../x'", "x/y", "Upper", "''", "'-lead'", "'a b'", "[x]"])
def test_catalog_rejects_app_names_outside_the_allowlist(tmp_path, app):
    """The app picks playbooks/apps/<app>/ on the controller, so only ^[a-z0-9][a-z0-9_-]*$ is
    accepted, with or without a playbooks dir to check against."""
    books = _playbooks(tmp_path, "x")
    for kwargs in ({}, {"playbooks_dir": books}):
        ucs, errors = catalog.load_usecases(_app_uc(tmp_path, app), **kwargs)
        assert any("roles.r1.app" in e for e in errors), (app, kwargs, errors)


def test_catalog_rejects_an_app_with_no_playbooks_directory(tmp_path):
    books = _playbooks(tmp_path, "real", "none")
    _, errors = catalog.load_usecases(_app_uc(tmp_path, "ghost"), playbooks_dir=books)
    hits = [e for e in errors if "roles.r1.app" in e]
    assert hits and "playbooks/apps/ghost" in hits[0], errors
    for ok in ("real", "none"):
        assert catalog.load_usecases(_app_uc(tmp_path, ok), playbooks_dir=books)[1] == []


def test_sync_checks_apps_against_the_configured_playbooks_dir(conn, tmp_path, monkeypatch):
    import dataclasses
    from service import config
    monkeypatch.setattr(config, "settings", dataclasses.replace(
        config.settings, playbooks_dir=_playbooks(tmp_path, "real")))
    with pytest.raises(catalog.SyncError) as e:
        catalog.sync(conn, _app_uc(tmp_path, "ghost"), ST_DIR, INV)
    assert any("roles.r1.app" in err for err in e.value.errors)
    assert models.usecase_by_name(conn, "appname") is None


def test_every_shipped_use_case_names_an_existing_app_directory():
    _, errors = catalog.load_usecases(UC_DIR, playbooks_dir=os.path.join(REPO, "playbooks"))
    assert errors == []


# ---- ml-tvm-host: ResNet50 on the x86 CPU in a VM (ONNX Runtime), the baseline for ml-tvm -----

def test_the_shipped_use_cases_load_with_the_host_mode_ml():
    """Host mode: one VM role on the traffic generator's host, nothing on the DPU, verify from
    that VM, and only the VM health rules (the ml_* rules read the DPU's exporter)."""
    ucs, errors = catalog.load_usecases(UC_DIR)
    assert errors == []
    by_name = {u["name"]: u for u in ucs}
    host, dpu = by_name["ml-tvm-host"], by_name["ml-tvm"]
    assert host["roles"] == {"infer": {"on": "tg_host", "vm": "tpl-ubuntu2204-dao",
                                       "install": ["ml-cpu"], "connect": "mgmt"}}
    assert not any(spec["on"] == "dpu" for spec in host["roles"].values())
    assert (host["variant"], host["requires"], host["hw_class"]) == \
        ("host-onnxruntime", ["e810"], dpu["hw_class"])
    assert host["verify"]["from"] == "infer"
    assert host["verify"]["cmd"] == "/usr/local/bin/daolab-ml-cpu-smoke"
    assert host["verify"]["match"] == dpu["verify"]["match"]       # the same success line
    assert host["verify"]["expect"] == {"success": "== 1"}
    rules = {r["name"]: r for r in host["health"]}
    assert list(rules) == ["vms_up", "ssh_reachable"]
    tls_rules = {r["name"]: r for r in by_name["tls-proxy-nginx-host"]["health"]}
    assert all(rules[n] == tls_rules[n] for n in rules)


def test_sync_seeds_the_host_mode_ml_with_its_doc_page(conn):
    catalog.sync(conn, UC_DIR, ST_DIR, INV)
    uc = models.usecase_by_name(conn, "ml-tvm-host")
    assert uc["yaml_path"] and uc["variant"] == "host-onnxruntime"
    assert uc["description"] == ("ResNet50 inference on the x86 CPU in a host VM (ONNX Runtime, "
                                 "no DPU), the baseline for ml-tvm")
    assert uc["doc_url"] == models.usecase_by_name(conn, "ml-tvm")["doc_url"]
    assert uc["doc_summary"]
    tb01 = models.setup_by_name(conn, "tb-01")
    assert set(models.from_json(uc["requires"])) <= set(models.from_json(tb01["capabilities"]))
    # the seed list mirrors the root README's use-case table
    with open(os.path.join(REPO, "README.md"), encoding="utf-8") as fh:
        readme = fh.read()
    assert "| **ml-tvm-host** |" in readme
