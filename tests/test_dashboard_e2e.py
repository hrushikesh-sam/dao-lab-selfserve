"""The dashboard in a real browser against the real stack (API + engine, DAOLAB_RUNNER=mock):
a user clicks Deploy, picks an SSH key or a generated password, watches the reservation come up,
reads `ssh lab@<DPU>` and the password, and ends it; an admin sees the quarantine banner and
force-cleans. Skipped unless Playwright and a Chromium are installed
(pip install playwright; DAOLAB_TEST_CHROMIUM=/path/to/chromium if it is not on PATH)."""
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.request

import pytest

pw = pytest.importorskip("playwright.sync_api")
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHROMIUM = (os.environ.get("DAOLAB_TEST_CHROMIUM") or shutil.which("chromium-browser")
            or shutil.which("chromium") or shutil.which("google-chrome"))
pytestmark = pytest.mark.skipif(not CHROMIUM, reason="no chromium for the browser test")
KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBrowserTest0 alice@laptop"


def _port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def stack(tmp_path):
    port = _port()
    env = {**os.environ, "DAOLAB_DB_PATH": str(tmp_path / "daolab.db"),
           "DAOLAB_API_URL": f"http://127.0.0.1:{port}", "DAOLAB_INTERNAL_SECRET": "e2e",
           "DAOLAB_RUNNER": "mock", "DAOLAB_MOCK_STEP_SEC": "0.2",
           "DAOLAB_ENGINE_INTERVAL_SEC": "1", "DAOLAB_SLOT_MIN": "1",
           "DAOLAB_ARTIFACTS_DIR": str(tmp_path / "jobs"), "DAOLAB_LOG_LEVEL": "WARNING",
           "DAOLAB_OTEL_ENDPOINT": "", "DAOLAB_MOCK_FAIL": ""}
    py = sys.executable
    cli = [py, "-c", "from service.cli import main; main()"]
    subprocess.run(cli + ["init"], env=env, cwd=REPO, check=True, capture_output=True)
    subprocess.run(cli + ["sync"], env=env, cwd=REPO, check=True, capture_output=True)
    (tmp_path / "k.pub").write_text(KEY + "\n")
    tokens = {}
    for name, role in (("alice", "user"), ("boss", "admin")):
        out = subprocess.run(cli + ["add-user", name, str(tmp_path / "k.pub"), "--role", role],
                             env=env, cwd=REPO, check=True, capture_output=True, text=True).stdout
        tokens[name] = out.split("token: ")[1].splitlines()[0].strip()
    procs = [subprocess.Popen([py, "-m", "uvicorn", "service.api:app", "--host", "127.0.0.1",
                               "--port", str(port)], env=env, cwd=REPO,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)]

    def engine(**extra):
        p = subprocess.Popen([py, "-m", "service.engine", "--loop"], env={**env, **extra},
                             cwd=REPO, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        procs.append(p)
        return p

    eng = engine()
    for _ in range(50):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1)
            break
        except OSError:
            time.sleep(0.2)
    yield type("Stack", (), {"base": f"http://127.0.0.1:{port}", "tokens": tokens,
                             "engine": staticmethod(engine), "first_engine": eng})
    for p in procs:
        p.terminate()
        p.wait(timeout=10)


def _login(page, base, token, path="/"):
    # the dashboards load mermaid from a CDN and fall back to plain text without it: block it,
    # so the test is deterministic and runs offline
    page.route(re.compile(r"^https?://(?!127\.0\.0\.1)"), lambda route: route.abort())
    page.goto(base + path)
    page.fill("#gate-token", token)
    page.click("#gate button:has-text('Save')")


def _wait_state(page, wanted, timeout=60):
    t0, badge = time.time(), ""
    while time.time() - t0 < timeout:
        page.click("header button:has-text('refresh')")
        page.wait_for_timeout(700)
        badge = page.locator("#reservations tbody tr").first.locator("td").nth(3).inner_text()
        if any(w in badge for w in wanted):
            return badge
    raise AssertionError(f"timed out waiting for {wanted}, last {badge!r}")


@pytest.fixture
def browser():
    with pw.sync_playwright() as p:
        b = p.chromium.launch(executable_path=CHROMIUM, headless=True)
        yield b
        b.close()


def test_a_user_deploys_with_a_password_logs_in_details_and_ends_it(stack, browser):
    errors = []
    page = browser.new_page()
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("dialog", lambda d: d.accept())
    _login(page, stack.base, stack.tokens["alice"])
    row = page.locator("#catalog tbody tr", has=page.locator("code", has_text=re.compile("^vpp$")))
    row.locator("button:has-text('Deploy')").click()
    assert page.inner_text("#rm-title") == "Deploy vpp"
    assert page.input_value("#rm-key") == KEY                      # pre-filled from the profile
    login = " ".join(page.inner_text("#rm-login").split())          # the login, before deploying
    assert "as username lab at 10.68.0.190: ssh lab@10.68.0.190" in login
    page.check('input[name="rm-auth"][value="password"]')
    assert page.is_hidden("#rm-keybox") and page.is_visible("#rm-pwbox")
    page.click("#rm-submit")
    page.wait_for_selector("#banner.ok")
    assert "ssh lab@10.68.0.190" in page.inner_text("#banner-msg")
    _wait_state(page, ["ready", "active"])
    access = " ".join(page.locator(".access").first.inner_text().split())
    assert "ssh lab@10.68.0.190" in access and "••••" in access
    assert "host 10.68.0.190 copy username lab copy password ••••" in access
    page.locator(".access button:has-text('show')").click()
    pw_text = page.locator("[id^=pw-]").first.inner_text()
    assert len(pw_text) == 16 and pw_text.isalnum()
    vms = " ".join(page.locator("table.creds tbody").first.inner_text().split())
    assert "10.68.1." in vms and "the password above" in vms
    page.locator("button:has-text('End now')").first.click()
    _wait_state(page, ["released"])
    assert errors == []


def test_a_user_deploys_with_their_key(stack, browser):
    page = browser.new_page()
    _login(page, stack.base, stack.tokens["alice"])
    page.locator("#catalog tbody tr", has=page.locator("code", has_text=re.compile("^vpp$"))) \
        .locator("button:has-text('Deploy')").click()
    page.click("#rm-submit")
    _wait_state(page, ["ready", "active"])
    access = " ".join(page.locator(".access").first.inner_text().split())
    assert "your SSH key ssh-ed25519 …alice@laptop" in access
    assert "username lab copy login with your SSH key" in access and "(no password)" in access


def test_an_admin_sees_the_quarantine_and_clears_it(stack, browser):
    stack.first_engine.terminate()
    stack.first_engine.wait(timeout=10)
    stack.engine(DAOLAB_MOCK_FAIL="cleanup")                   # cleanup leaves residue
    user = browser.new_page()
    user.on("dialog", lambda d: d.accept())
    _login(user, stack.base, stack.tokens["alice"])
    user.locator("#catalog tbody tr", has=user.locator("code", has_text=re.compile("^vpp$"))) \
        .locator("button:has-text('Deploy')").click()
    user.click("#rm-submit")
    _wait_state(user, ["ready", "active"])
    user.locator("button:has-text('End now')").first.click()
    admin = browser.new_page()
    admin.on("dialog", lambda d: d.accept())
    _login(admin, stack.base, stack.tokens["boss"], "/admin.html")
    for _ in range(60):
        admin.click("header button:has-text('refresh')")
        admin.wait_for_timeout(700)
        if admin.locator(".quarantine").count():
            break
    banner = " ".join(admin.locator(".quarantine").inner_text().split())
    assert "residue after cleanup" in banner and "vm:daolab-r1-" in banner
    admin.locator("button:has-text('Mark clean without verifying')").click()
    admin.wait_for_timeout(1000)
    admin.click("header button:has-text('refresh')")
    admin.wait_for_timeout(1000)
    assert "available" in admin.locator("#detail-body .kv").first.inner_text()
    assert admin.locator(".quarantine").count() == 0


def test_admin_tables_have_matching_cell_counts(stack, browser):
    user = browser.new_page()
    _login(user, stack.base, stack.tokens["alice"])
    user.locator("#catalog tbody tr", has=user.locator("code", has_text=re.compile("^vpp$"))) \
        .locator("button:has-text('Deploy')").click()
    user.click("#rm-submit")
    _wait_state(user, ["ready", "active"])

    admin = browser.new_page()
    _login(admin, stack.base, stack.tokens["boss"], "/admin.html")
    for _ in range(60):
        admin.click("header button:has-text('refresh')")
        admin.wait_for_timeout(700)
        if admin.locator("#all-res tbody tr").count():
            break
    admin.wait_for_selector("#all-res tbody tr")
    for table in ("all-res", "users"):
        expected = admin.locator(f"#{table} thead tr th").count()
        rows = admin.locator(f"#{table} tbody tr")
        assert rows.count() > 0, f"#{table}: no body rows"
        counts = rows.evaluate_all("rs => rs.map(r => r.querySelectorAll('td').length)")
        assert all(count == expected for count in counts), \
            f"#{table}: header has {expected} columns, body rows have {counts}"


# "Run on" picker (PR B): a use case X whose sibling X-host is also in GET /usecases is one
# catalog row, and its Deploy dialog picks which of the two POST /reservations gets. GET
# /usecases is replaced by a made-up catalog; POST /reservations is captured and answered with
# a fake reservation (the -host use case is not in the real catalog). No API change.
TLS, TLS_HOST = "tls-proxy-nginx", "tls-proxy-nginx-host"
DPU_TEXT = "DPU — TLS offloaded to the OCTEON's crypto engine (CPT)"
HOST_TEXT = "Host only — software TLS in a VM on the x86 host, no DPU"
HOST_HINT = "The proxy runs in its own VM; its ssh line appears on the reservation card once it is up."


def _uc(name, available=True, reason=None, missing=(), variant=None, description=None):
    return {"name": name, "description": description or f"about {name}", "variant": variant,
            "status": "active", "doc_url": None, "doc_summary": None, "requires": [],
            "hw_class": None, "roles": {}, "setups": [], "available": available,
            "reason": None if available else (reason or "no_free_slot"),
            "missing": list(missing), "next_free_at": None, "deployable": True,
            "dpu_login": None if name == "diy" else "lab"}


def _picker_page(stack, browser, catalog):
    """A user page whose catalog is `seen.catalog` (change it, then refresh)."""
    from types import SimpleNamespace
    page = browser.new_page()
    seen = SimpleNamespace(catalog=catalog, errors=[], dialogs=[], posted=[])
    page.on("pageerror", lambda e: seen.errors.append(str(e)))
    page.on("dialog", lambda d: (seen.dialogs.append(d.message), d.dismiss()))

    def usecases(route):
        if route.request.method == "GET":
            return route.fulfill(json=seen.catalog)
        return route.continue_()

    def reservations(route):
        if route.request.method != "POST":
            return route.continue_()
        body = route.request.post_data_json
        seen.posted.append(body)
        return route.fulfill(status=201, json={
            "id": 7, "usecase": body["usecase"], "setup": "setup-01",
            "start_at": "2026-12-21T10:00:00Z", "end_at": "2026-12-21T11:00:00Z",
            "requested_start_at": "2026-12-21T10:00:00Z", "shifted": False, "access": None})

    page.route(re.compile(r"/usecases$"), usecases)
    page.route(re.compile(r"/reservations$"), reservations)
    _login(page, stack.base, stack.tokens["alice"])
    page.wait_for_selector("#catalog tbody tr")
    return page, seen


def _names(page):
    return page.locator("#catalog tbody tr td:first-child code").all_inner_texts()


def _row(page, name):
    return page.locator("#catalog tbody tr",
                        has=page.locator("code", has_text=re.compile("^" + re.escape(name) + "$")))


def _options(page):
    return page.locator("#rm-target option").evaluate_all(
        "os => os.map(o => [o.value, o.textContent, o.disabled, o.title])")


def _reload_catalog(page, seen, catalog):
    seen.catalog = catalog
    with page.expect_response(re.compile(r"/usecases$")):
        page.click("header button:has-text('refresh')")
    page.wait_for_timeout(300)                                       # the render after the reply


def test_a_host_sibling_folds_into_one_row_with_a_run_on_choice(stack, browser):
    page, seen = _picker_page(stack, browser, [
        _uc("vpp"), _uc(TLS, variant="nginx"), _uc(TLS_HOST, variant="nginx-host")])
    assert _names(page) == ["vpp", TLS]                            # no row for the -host twin
    row = _row(page, TLS)
    assert row.locator("button:has-text('Deploy')").count() == 1
    assert row.locator(".variant").inner_text() == "nginx"
    assert row.locator(".modes").inner_text() == "DPU or host"
    assert _row(page, "vpp").locator(".modes").count() == 0

    row.locator("button:has-text('Deploy')").click()
    assert page.is_visible("#rm-target")
    assert page.inner_text("label[for=rm-target]") == "Run TLS on"
    assert _options(page) == [[TLS, DPU_TEXT, False, ""], [TLS_HOST, HOST_TEXT, False, ""]]
    assert page.input_value("#rm-target") == TLS                    # default: the DPU
    assert page.inner_text("#rm-title") == f"Deploy {TLS}"
    assert page.is_hidden("#rm-target-hint")
    assert "as username lab" in page.inner_text("#rm-login")        # the DPU login line stays
    page.select_option("#rm-target", TLS_HOST)
    assert page.inner_text("#rm-title") == f"Deploy {TLS_HOST}"
    assert page.inner_text("#rm-target-hint") == HOST_HINT
    page.select_option("#rm-target", TLS)
    assert page.inner_text("#rm-title") == f"Deploy {TLS}" and page.is_hidden("#rm-target-hint")
    page.select_option("#rm-target", TLS_HOST)
    page.click("#rm-submit")
    page.wait_for_selector("#banner.ok")
    assert seen.posted == [{"usecase": TLS_HOST, "start_at": "now", "hours": 1, "ssh_pubkey": KEY}]
    assert f"deploying {TLS_HOST} as #7" in page.inner_text("#banner-msg")

    _row(page, TLS).locator("button:has-text('Deploy')").click()     # reopened: back to the DPU
    assert page.input_value("#rm-target") == TLS
    page.click("#rm-submit")
    page.wait_for_selector("#reserve-modal", state="hidden")         # closed once POST answered
    assert seen.posted[-1]["usecase"] == TLS

    _row(page, "vpp").locator("button:has-text('Deploy')").click()   # other use cases: no choice
    assert page.is_hidden("#rm-target-box") and page.inner_text("#rm-title") == "Deploy vpp"
    page.click("[data-action=close-reserve]")

    _row(page, TLS).locator("button.info").click()                  # "i" still shows X
    assert page.inner_text("#im-title code") == TLS
    assert seen.errors == [] and seen.dialogs == []


def test_an_unavailable_mode_is_disabled_and_both_unavailable_hides_deploy(stack, browser):
    page, seen = _picker_page(stack, browser, [
        _uc(TLS, available=False, reason="no_free_slot"), _uc(TLS_HOST)])
    row = _row(page, TLS)
    assert _names(page) == [TLS]
    assert row.locator("td").nth(3).inner_text() == "available"     # the host mode is free
    row.locator("button:has-text('Deploy')").click()
    assert _options(page) == [[TLS, DPU_TEXT, True, "no free slot within horizon"],
                              [TLS_HOST, HOST_TEXT, False, ""]]
    assert page.input_value("#rm-target") == TLS_HOST
    assert page.inner_text("#rm-title") == f"Deploy {TLS_HOST}"
    assert page.inner_text("#rm-target-hint") == HOST_HINT
    page.click("#rm-submit")
    page.wait_for_selector("#banner.ok")
    assert seen.posted[-1]["usecase"] == TLS_HOST

    _reload_catalog(page, seen, [_uc(TLS, available=True), _uc(TLS_HOST, available=False,
                                                                reason="not_enabled")])
    _row(page, TLS).locator("button:has-text('Deploy')").click()
    assert _options(page)[1] == [TLS_HOST, HOST_TEXT, True, "not enabled on this lab yet"]
    assert page.input_value("#rm-target") == TLS
    page.click("[data-action=close-reserve]")

    _reload_catalog(page, seen, [
        _uc(TLS, available=False, reason="not_enabled"),
        _uc(TLS_HOST, available=False, reason="unmet_capability", missing=["x86_vm"])])
    row = _row(page, TLS)
    assert _names(page) == [TLS]
    assert row.locator("button:has-text('Deploy')").count() == 0
    assert row.locator("td").nth(3).inner_text() == "not enabled on this lab yet"
    assert seen.errors == []


def test_a_catalog_without_host_siblings_is_unchanged(stack, browser):
    page, seen = _picker_page(stack, browser, [
        _uc("vpp"), _uc("smartnic"), _uc("ml-tvm"), _uc("lonely-host"), _uc("diy")])
    assert _names(page) == ["vpp", "smartnic", "ml-tvm", "lonely-host", "diy"]
    assert page.locator("#catalog .modes").count() == 0
    for name in ("vpp", "lonely-host"):
        _row(page, name).locator("button:has-text('Deploy')").click()
        assert page.is_hidden("#rm-target-box") and page.inner_text("#rm-title") == f"Deploy {name}"
        page.click("#rm-submit")
        page.wait_for_selector("#banner.ok")
        assert seen.posted[-1]["usecase"] == name
    _row(page, "diy").locator("button:has-text('Deploy')").click()
    assert page.is_hidden("#rm-target-box") and page.is_visible("#rm-diy")
    assert seen.errors == []


def test_hostile_names_in_a_host_pair_stay_inert_text(stack, browser):
    from tests.test_dashboard_xss import HOSTILE
    name, host = HOSTILE["usecase"], HOSTILE["usecase"] + "-host"
    page, seen = _picker_page(stack, browser, [
        _uc(name, available=False, reason="unmet_capability", missing=[HOSTILE["username"]],
            variant=HOSTILE["setup"], description=HOSTILE["residue"]),
        _uc(host, variant=HOSTILE["setup"], description=HOSTILE["residue"])])
    assert _names(page) == [name]
    row = page.locator("#catalog tbody tr")
    assert row.locator(".variant").inner_text() == HOSTILE["setup"]
    assert row.locator("td").nth(1).inner_text() == HOSTILE["residue"]
    deploy = row.locator("button:has-text('Deploy')")
    assert deploy.get_attribute("data-name") == name
    deploy.click()
    assert _options(page) == [[name, "DPU", True, "missing: " + HOSTILE["username"]], [host, "Host only — in a VM on the x86 host, no DPU", False, ""]]
    assert page.inner_text("#rm-title") == f"Deploy {host}"
    assert page.locator("#catalog img, #catalog svg, #reserve-modal img, #reserve-modal svg") \
        .count() == 0
    page.click("#rm-submit")
    page.wait_for_selector("#banner.ok")
    assert seen.posted[-1]["usecase"] == host
    assert seen.errors == [] and seen.dialogs == []


# ml-tvm + ml-tvm-host: the same fold, with the ML dialog's own label, option texts and hint.
# The DPU login line (#rm-login) follows the selected option, not the row's base use case.
ML, ML_HOST = "ml-tvm", "ml-tvm-host"
ML_DPU_TEXT = "DPU — ResNet50 on the OCTEON's ML engine (MLIP)"
ML_HOST_TEXT = "Host only — ResNet50 on the x86 CPU in a VM (ONNX Runtime), no DPU"
ML_HINT = "The model runs in its own VM; its ssh line appears on the reservation card once it is up."


def test_the_ml_pair_folds_with_its_own_dialog_texts(stack, browser):
    page, seen = _picker_page(stack, browser, [
        _uc("vpp"), _uc(ML, variant="shipped-models"), _uc(ML_HOST, variant="host-onnxruntime"),
        _uc(TLS), _uc(TLS_HOST)])
    assert _names(page) == ["vpp", ML, TLS]
    row = _row(page, ML)
    assert row.locator(".modes").inner_text() == "DPU or host"

    row.locator("button:has-text('Deploy')").click()
    assert page.inner_text("label[for=rm-target]") == "Run inference on"
    assert _options(page) == [[ML, ML_DPU_TEXT, False, ""], [ML_HOST, ML_HOST_TEXT, False, ""]]
    assert page.input_value("#rm-target") == ML
    assert page.inner_text("#rm-title") == f"Deploy {ML}"
    assert page.is_hidden("#rm-target-hint")
    assert "as username lab" in page.inner_text("#rm-login")
    page.select_option("#rm-target", ML_HOST)
    assert page.inner_text("#rm-title") == f"Deploy {ML_HOST}"
    assert page.inner_text("#rm-target-hint") == ML_HINT
    # GET /usecases gives a -host row the DPU login too (a host-mode booking still opens the
    # board's `lab` login), so the line stays, now built from the selected row
    assert "as username lab" in page.inner_text("#rm-login")
    page.click("#rm-submit")
    page.wait_for_selector("#banner.ok")
    assert seen.posted[-1]["usecase"] == ML_HOST

    # the TLS dialog opened after it has the TLS texts again, word for word
    _row(page, TLS).locator("button:has-text('Deploy')").click()
    assert page.inner_text("label[for=rm-target]") == "Run TLS on"
    assert _options(page) == [[TLS, DPU_TEXT, False, ""], [TLS_HOST, HOST_TEXT, False, ""]]
    page.select_option("#rm-target", TLS_HOST)
    assert page.inner_text("#rm-target-hint") == HOST_HINT
    page.click("[data-action=close-reserve]")
    assert seen.errors == [] and seen.dialogs == []


def test_the_dpu_login_line_follows_the_selected_option(stack, browser):
    host = {**_uc(ML_HOST), "dpu_login": None}
    page, seen = _picker_page(stack, browser, [_uc(ML), host])
    _row(page, ML).locator("button:has-text('Deploy')").click()
    assert page.is_visible("#rm-login") and "as username lab" in page.inner_text("#rm-login")
    page.select_option("#rm-target", ML_HOST)
    assert page.inner_text("#rm-title") == f"Deploy {ML_HOST}"
    assert page.inner_text("#rm-target-hint") == ML_HINT
    assert page.is_hidden("#rm-login")
    page.select_option("#rm-target", ML)
    assert page.is_visible("#rm-login") and "as username lab" in page.inner_text("#rm-login")
    page.click("[data-action=close-reserve]")

    # only the host mode free: the dialog opens on it, with no DPU login line
    _reload_catalog(page, seen, [_uc(ML, available=False, reason="no_free_slot"), host])
    _row(page, ML).locator("button:has-text('Deploy')").click()
    assert page.input_value("#rm-target") == ML_HOST
    assert page.is_hidden("#rm-login")
    assert seen.errors == []
