"""B-113b: dashboard snapshot/key/approval/tripwire views (static + lint)."""
import html
import json
import re
from html.parser import HTMLParser
from pathlib import Path

from tests.test_dashboard_xss import HOSTILE, function_body

REPO = Path(__file__).resolve().parents[1]
USER = (REPO / "dashboard" / "user.html").read_text(encoding="utf-8")
ADMIN = (REPO / "dashboard" / "admin.html").read_text(encoding="utf-8")
SNAP = (REPO / "dashboard" / "snapshots.js").read_text(encoding="utf-8")


def scripts(*texts):
    out = []
    for text in texts:
        if "<script" in text.lower():
            out.extend(m.group(1) for m in re.finditer(r"(?is)<script\b[^>]*>(.*?)</script>", text))
        else:
            out.append(text)
    return "\n".join(out)


def fetch_urls(*texts):
    text = scripts(*texts)
    urls = []
    for m in re.finditer(r"""\bfetch\(\s*(?:`([^`]+)`|'([^']+)'|"([^"]+)")""", text):
        urls.append(next(g for g in m.groups() if g is not None))
    for m in re.finditer(r"""\bapi\(\s*(?:`([^`]+)`|'([^']+)'|"([^"]+)")""", text):
        urls.append(next(g for g in m.groups() if g is not None))
    return urls


def normalize(url):
    url = url.split("?", 1)[0]
    url = re.sub(r"\$\{[^}]+\}", "{id}", url)
    url = re.sub(r"/\d+(?=/|$)", "/{id}", url)
    url = re.sub(r"/[0-9a-f]{32}(?=/|$)", "/{public_id}", url)
    url = re.sub(r"^/admin/setups/[^/]+/force-clean$", "/admin/setups/{name}/force-clean", url)
    url = re.sub(r"^/admin/setups/[^/]+/snapshots$", "/admin/setups/{name}/snapshots", url)
    url = re.sub(r"^/admin/keys/[^/]+/activate$", "/admin/keys/{id}/activate", url)
    url = re.sub(r"^/admin/approvals/[^/]+/approve$", "/admin/approvals/{id}/approve", url)
    url = re.sub(r"^/admin/approvals/[^/]+/reject$", "/admin/approvals/{id}/reject", url)
    url = re.sub(r"^/reservations/[^/]+/jobs$", "/reservations/{id}/jobs", url)
    url = re.sub(r"^/reservations/[^/]+/events$", "/reservations/{id}/events", url)
    url = re.sub(r"^/reservations/[^/]+/health/probe$", "/reservations/{id}/health/probe", url)
    url = re.sub(r"^/reservations/[^/]+/health$", "/reservations/{id}/health", url)
    url = re.sub(r"^/reservations/[^/]+/redeploy$", "/reservations/{id}/redeploy", url)
    url = re.sub(r"^/reservations/[^/]+/cleanup$", "/reservations/{id}/cleanup", url)
    url = re.sub(r"^/reservations/[^/]+$", "/reservations/{id}", url)
    url = re.sub(r"^/users/[^/]+$", "/users/{id}", url)
    url = re.sub(r"^/usecases/[^/]+$", "/usecases/{name}", url)
    if url in ("/admin/keys/", "/admin/approvals/", "/admin/setups/"):
        return "__prefix__"
    return url


def test_user_has_snapshot_key_approval_sections():
    for needle in ["My keys", "My snapshots", "Approvals"]:
        assert needle in USER
    for needle in ["id=\"keys-body\"", "id=\"snapshots-body\"", "id=\"my-approvals-body\""]:
        assert needle in USER
    assert "daolab snapshot delete" in USER or "snapshot delete" in SNAP
    assert "daolab approvals cancel" in USER or "approvals cancel" in SNAP


def test_admin_has_key_approval_snapshot_tripwire_sections():
    for needle in ["Pending keys", "Approvals queue", "Quarantined setups"]:
        assert needle in ADMIN
    for needle in ["id=\"admin-keys-body\"", "id=\"admin-approvals-body\""]:
        assert needle in ADMIN
    assert "request/approve/reject" in ADMIN.lower() or "Approve" in ADMIN
    assert "you cannot approve your own request" in ADMIN or "requested by you" in SNAP
    assert "restore_incomplete" in SNAP
    assert "home:lab" in SNAP
    assert "tripwire" in SNAP


def test_snapshots_js_has_no_dangerous_sinks():
    forbidden = [
        r"\.innerHTML\b",
        r"insertAdjacentHTML\s*\(",
        r"outerHTML\b",
        r"document\.write\s*\(",
        r"\beval\s*\(",
        r"\bnew\s+Function\s*\(",
        r"\bon[a-z]+\s*=",
    ]
    for pat in forbidden:
        assert not re.search(pat, SNAP), pat
    assert "textContent" in SNAP
    assert "createElement" in SNAP


def test_snapshots_js_loaded_by_pages():
    assert 'src="/dashboard/snapshots.js"' in USER or "src=\"/dashboard/snapshots.js\"" in USER
    assert 'src="/dashboard/snapshots.js"' in ADMIN or "src=\"/dashboard/snapshots.js\"" in ADMIN


def test_pages_only_call_documented_endpoints():
    urls = fetch_urls(USER, ADMIN)
    prefixes = ("/admin/keys/", "/admin/approvals/", "/admin/setups/")
    allowed = {
        "/whoami",
        "/usecases", "/usecases/{name}",
        "/reservations", "/reservations/{id}", "/reservations/{id}/jobs", "/reservations/{id}/events",
        "/reservations/{id}/health", "/reservations/{id}/health/probe", "/reservations/{id}/redeploy", "/reservations/{id}/cleanup",
        "/pools", "/setups", "/admin/setups/{name}/force-clean", "/admin/setups/{name}/snapshots",
        "/users", "/users/{id}",
        "/keys", "/admin/keys", "/admin/keys/{id}/activate",
        "/snapshots",
        "/admin/approvals", "/admin/approvals/{id}/approve", "/admin/approvals/{id}/reject",
        "/approvals",
    }
    bad = []
    for url in urls:
        n = normalize(url)
        if n == "__prefix__":
            continue
        if n.startswith("http"):
            bad.append(url)
            continue
        if n not in allowed:
            bad.append(url + " -> " + n)
    assert not bad, bad


def test_no_inline_handlers_or_innerhtml_in_snapshots_js():
    assert not re.search(r"(?i)\bon[a-z]+\s*=", SNAP)
    assert ".innerHTML" not in SNAP


# ---- B-113b review fixes ----------------------------------------------------
# Same approach as test_dashboard_xss.py: no browser, no JS runtime. The source
# is read as text and every path a row field can take is followed statically.

FIX_FILES = ("dashboard/admin.html", "dashboard/user.html", "dashboard/snapshots.js",
             "service/api.py", "tests/test_dashboard_views.py")

# Every API field snapshots.js renders (keys, snapshots, approvals, dirty rows).
SNAP_FIELDS = ("fingerprint", "state", "username", "created_at", "activated_at",
               "public_id", "setup", "held_by", "delete_after", "action", "target_ref",
               "requested_by", "decided_by", "residue", "id", "user")
# Plain parameters that carry API data into a renderer.
SNAP_PARAMS = ("setupName", "enabled", "meId")
# Helpers whose arguments only ever reach textContent, a text node or dataset.
TEXT_SINKS = frozenset({"make", "textCell", "code", "badge", "stateBadge", "cmdBox",
                        "createTextNode", "btn"})
# Builtins that return a string built from their argument.
STRING_CALLS = frozenset({"String", "exec", "match"})
CONDITIONS = frozenset({"if", "while", "switch", "for"})
NOT_ROWS = frozenset({"dataset", "document", "window", "opts", "DaolabViews", "Object"})
# The only DOM properties snapshots.js may assign, and the only methods it may call.
ALLOWED_PROPS = frozenset({"textContent", "className", "type", "colSpan", "disabled",
                           "title", "dataset"})
ALLOWED_METHODS = frozenset({"createElement", "createTextNode", "append", "replaceChildren",
                             "entries", "forEach", "indexOf", "match", "exec"})
SAFE_TAGS = frozenset({"td", "tr", "span", "div", "code", "button", "ul", "li", "b"})
_IDENT = r"[A-Za-z_$][\w$]*"


def js_blank(src):
    """Blank comments and the contents of strings and regex literals (same length),
    so brackets and names inside them are never mistaken for code."""
    out = list(src)
    i, n = 0, len(src)

    def blank(a, b):
        for k in range(a, b):
            if out[k] != "\n":
                out[k] = " "

    while i < n:
        c = src[i]
        if src.startswith("//", i):
            end = src.find("\n", i)
            end = n if end < 0 else end
            blank(i, end)
            i = end
        elif src.startswith("/*", i):
            end = src.find("*/", i + 2)
            end = n if end < 0 else end + 2
            blank(i, end)
            i = end
        elif c in "\"'`":
            j = i + 1
            while j < n and src[j] != c:
                j += 2 if src[j] == "\\" else 1
            blank(i + 1, j)
            i = j + 1
        elif c == "/" and re.search(r"(?:[(,=:\[!&|?{};]|\breturn)\s*$", src[:i]):
            j, in_class = i + 1, False
            while j < n and (in_class or src[j] != "/"):
                if src[j] == "\\":
                    j += 1
                elif src[j] == "[":
                    in_class = True
                elif src[j] == "]":
                    in_class = False
                j += 1
            blank(i + 1, j)
            i = j + 1
        else:
            i += 1
    return "".join(out)


def _match_close(js, open_at):
    depth = 0
    for k in range(open_at, len(js)):
        if js[k] in "([{":
            depth += 1
        elif js[k] in ")]}":
            depth -= 1
            if depth == 0:
                return k
    return len(js) - 1


def _functions(js):
    """name -> (body_start, body_end) for every `function name(...) {...}`."""
    found = {}
    for m in re.finditer(r"\bfunction\s+(" + _IDENT + r")\s*\(", js):
        open_brace = js.find("{", _match_close(js, m.end() - 1))
        found[m.group(1)] = (open_brace, _match_close(js, open_brace))
    return found


def _enclosing(funcs, pos):
    inside = [(end - start, name) for name, (start, end) in funcs.items() if start < pos < end]
    return min(inside)[1] if inside else None


class _Taint:
    """Follows one value from where it is read to where it ends up."""

    def __init__(self, js):
        self.js = js
        self.funcs = _functions(js)

    def line(self, pos):
        return self.js.count("\n", 0, pos) + 1

    def check(self, start, end, seen):
        """None if the expression js[start:end] only reaches text, else a reason."""
        js = self.js
        if re.match(r"\s*(?:===|!==|==|!=|<=|>=|<|>|\?(?![.?]))", js[end:]) or \
                re.search(r"(?:===|!==|==|!=|!)\s*$", js[:start]):
            return None  # compared or used as a condition: never rendered
        depth = 0
        k = start - 1
        while k >= 0:
            c = js[k]
            if c in ")]}":
                depth += 1
            elif c in "([" and depth:
                depth -= 1
            elif c == "{" and depth:
                depth -= 1
            elif c == "[":
                return f"line {self.line(start)}: used inside [ ]"
            elif c == "(":
                callee = re.search(r"(" + _IDENT + r")\s*$", js[:k])
                name = callee.group(1) if callee else None
                if name in CONDITIONS or name in TEXT_SINKS:
                    return None
                close = _match_close(js, k) + 1
                if name is None:  # grouping parentheses
                    return self.check(k, close, seen)
                if name in STRING_CALLS or (name in self.funcs and name not in TEXT_SINKS):
                    return self.check(callee.start(1), close, seen)
                return f"line {self.line(start)}: passed to {name}()"
            elif c == "{":
                before = js[:k].rstrip()
                if before.endswith((")", "=>", "else", "try")):
                    return self.statement(k + 1, start, seen)
                # object literal: the object is what gets passed on
            elif c == ";" and not depth:
                return self.statement(k + 1, start, seen)
            k -= 1
        return self.statement(0, start, seen)

    def statement(self, stmt_start, pos, seen):
        js = self.js
        head = js[stmt_start:pos]
        decl = re.match(r"\s*(?:const|let|var)\s+(" + _IDENT + r")\s*=", head)
        if decl:
            return self.uses(decl.group(1), _enclosing(self.funcs, pos), pos, seen)
        if re.match(r"\s*(?:if\s*\([^()]*\)\s*)?return\b", head):
            func = _enclosing(self.funcs, pos)
            return self.calls_of(func, seen) if func else f"line {self.line(pos)}: top-level return"
        return f"line {self.line(pos)}: unhandled statement {head.strip()[:60]!r}"

    def uses(self, name, func, after, seen):
        """Check every later use of a local (or parameter) name inside its function."""
        key = ("local", name, func)
        if key in seen:
            return None
        seen = seen | {key}
        start, end = self.funcs[func] if func else (0, len(self.js))
        for m in re.finditer(r"(?<![\w$.])" + re.escape(name) + r"(?![\w$])", self.js):
            if not (max(start, after) < m.start() < end):
                continue
            rest = self.js[m.end():]
            if re.match(r"\s*=(?![=>])", rest):
                return f"line {self.line(m.start())}: {name} reassigned"
            if re.match(r"\s*:", rest) and re.search(r"[{,]\s*$", self.js[:m.start()]):
                continue  # an object key, not the value
            reason = self.check(m.start(), m.end(), seen)
            if reason:
                return f"{name}: {reason}"
        return None

    def calls_of(self, func, seen):
        """A helper returns tainted text: every call of it must only reach text."""
        key = ("return", func)
        if key in seen:
            return None
        seen = seen | {key}
        for m in re.finditer(r"(?<![\w$.])" + re.escape(func) + r"\s*\(", self.js):
            if re.search(r"\bfunction\s*$", self.js[:m.start()]):
                continue
            reason = self.check(m.start(), _match_close(self.js, m.end() - 1) + 1, seen)
            if reason:
                return f"{func}(): {reason}"
        return None


def taint_audit(src, fields=SNAP_FIELDS, params=SNAP_PARAMS):
    """Return (failures, reads): each read of `row.<field>` or of a data parameter
    must end in textContent / a text node / dataset / a comparison."""
    js = js_blank(src)
    audit = _Taint(js)
    failures, reads = [], {}
    pattern = r"(?<![\w$.])(" + _IDENT + r")\.(" + "|".join(fields) + r")(?![\w$])(?!\s*\()"
    for m in re.finditer(pattern, js):
        if m.group(1) in NOT_ROWS or re.match(r"\s*=(?![=>])", js[m.end():]):
            continue
        reads[m.group(2)] = reads.get(m.group(2), 0) + 1
        reason = audit.check(m.start(), m.end(), frozenset())
        if reason:
            failures.append(f"{m.group(0)}: {reason}")
    for name in params:
        for func, (start, _end) in audit.funcs.items():
            header = js[:start][js.rfind("function", 0, start):]
            if re.search(r"[(,]\s*" + re.escape(name) + r"\s*[,)]", header):
                reads[name] = reads.get(name, 0) + 1
                reason = audit.uses(name, func, start, frozenset())
                if reason:
                    failures.append(reason)
    return failures, reads


class _Tags(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags, self.attrs, self.data = [], [], []

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        self.attrs.extend(attrs)

    def handle_data(self, data):
        self.data.append(data)


def _hostile_values():
    """Every HOSTILE value from the B-113a audit, under every new field."""
    return {f"{field}/{kind}": value for field in SNAP_FIELDS + SNAP_PARAMS
            for kind, value in HOSTILE.items()}


def test_snapshots_js_every_field_reaches_text_only():
    failures, reads = taint_audit(SNAP)
    assert not failures, failures
    missing = [f for f in SNAP_FIELDS + SNAP_PARAMS if not reads.get(f)]
    assert not missing, f"fields never read by snapshots.js (audit would be vacuous): {missing}"


def test_snapshots_js_writes_only_text_properties_and_safe_methods():
    js = js_blank(SNAP)
    for m in re.finditer(r"(" + _IDENT + r")((?:\.[\w$]+|\[[^\]]*\])+)\s*=(?![=>])", js):
        if m.group(0).startswith("window.DaolabViews"):
            continue  # the module's single export
        first = re.match(r"\.([\w$]+)|\[", m.group(2))
        assert first.group(1) in ALLOWED_PROPS, f"assignment to {m.group(0).strip()}"
    methods = set(re.findall(r"\.([\w$]+)\s*\(", js))
    assert methods <= ALLOWED_METHODS, f"unexpected DOM/method calls: {methods - ALLOWED_METHODS}"
    for pat in (r"setAttribute", r"\bsrcdoc\b", r"\.src\b", r"\.href\b", r"DOMParser",
                r"createContextualFragment", r"\bset(?:Timeout|Interval)\s*\(", r"\bimport\s*\("):
        assert not re.search(pat, js), pat
    make = function_body(SNAP, "make")
    assert "n.textContent = escText(value)" in make
    assert "b.dataset[k] = String(v)" in function_body(SNAP, "btn")
    make_calls = [m for m in re.finditer(r"(?<![\w$.])make\(\s*", SNAP)
                  if not re.search(r"\bfunction\s*$", SNAP[:m.start()])]
    tags = [re.match(r'"([a-z]+)"', SNAP[m.end():]) for m in make_calls]
    assert make_calls and all(tags), "make() must always get a literal tag name"
    assert {t.group(1) for t in tags} <= SAFE_TAGS, {t.group(1) for t in tags} - SAFE_TAGS
    created = re.findall(r"createElement\(\s*([^)]*)\)", SNAP)
    assert all(t == "tag" or t.strip('"') in SAFE_TAGS for t in created), created


def test_hostile_values_stay_inert_as_text_and_dataset():
    for label, value in _hostile_values().items():
        # textContent / createTextNode: serialised as a text node
        parser = _Tags()
        parser.feed("<td>" + html.escape(value, quote=False) + "</td>")
        parser.close()
        assert parser.tags == ["td"], f"{label}: injected {parser.tags}"
        assert "".join(parser.data) == value, f"{label}: text changed"
        # btn() data: serialised as a data-* attribute value
        parser = _Tags()
        parser.feed('<button data-name="' + html.escape(value, quote=True) + '"></button>')
        parser.close()
        assert parser.tags == ["button"], f"{label}: injected {parser.tags}"
        assert parser.attrs == [("data-name", value)], f"{label}: attribute changed"


def test_taint_audit_catches_planted_sinks():
    ok = 'function make(t,c,v){}\nfunction r(rows){ rows.forEach(s => { make("td", null, s.setup); }); }'
    assert taint_audit(ok, fields=("setup",), params=())[0] == []
    planted = [
        'function r(rows){ rows.forEach(s => { td.innerHTML = s.setup; }); }',
        'function r(rows){ rows.forEach(s => { td.setAttribute("href", s.setup); }); }',
        'function r(rows){ rows.forEach(s => { const x = "a" + s.setup; div.append(x); }); }',
        'function h(s){ return "<b>" + String(s.setup); }\n'
        'function r(rows){ rows.forEach(s => { el.insertAdjacentHTML("beforeend", h(s)); }); }',
    ]
    for src in planted:
        failures, reads = taint_audit(src, fields=("setup",), params=())
        assert reads.get("setup") and failures, src


def test_admin_setup_detail_renders_snapshot_switch():
    body = function_body(scripts(ADMIN), "renderDetail")
    assert body, "admin.html: renderDetail not found"
    m = re.search(r"DaolabViews\.renderSetupSnapshotControls\(\s*(" + _IDENT + r")\s*,"
                  r"\s*([^,()]+?)\s*,\s*([^,()]+?)\s*\)", body)
    assert m, "renderDetail never calls DaolabViews.renderSetupSnapshotControls"
    assert (m.group(2), m.group(3)) == ("s.name", "s.snapshot_enabled"), m.group(0)
    assert re.search(r"\bbody\.append\([^;]*\b" + re.escape(m.group(1)) + r"\b", body), \
        "the snapshot switch container is never attached to the detail body"


def test_admin_snapshot_switch_body_matches_api(api_env):
    flag = function_body(scripts(ADMIN), "setSnapshotFlag")
    m = re.search(r"api\('/admin/setups/' \+ encodeURIComponent\(name\) \+ '/snapshots',"
                  r"\s*\{method:'POST', body:\{(\w+): enabled\}\}\)", flag)
    assert m and m.group(1) == "enabled", flag
    assert re.search(r"catch \(e\) \{ reportError\(e\); \}", flag), "409 must reach reportError"
    headers = {"Authorization": "Bearer " + api_env.admin_token}
    name = api_env.client.get("/setups", headers=headers).json()[0]["name"]
    for enabled in (True, False):
        r = api_env.client.post(f"/admin/setups/{name}/snapshots", headers=headers,
                                json={m.group(1): enabled})
        assert r.status_code == 200, r.text
        listed = {s["name"]: s for s in api_env.client.get("/setups", headers=headers).json()}
        assert listed[name]["snapshot_enabled"] is enabled


def test_approval_held_snapshot_shows_approvals_cancel():
    body = function_body(SNAP, "snapshotCommand")
    assert body, "snapshots.js: snapshotCommand not found"
    lit = re.search(r"/(\^approval:[^/]*\$)/\.exec\(", body)
    assert lit, body
    held = re.compile(lit.group(1).replace(r"\d", "[0-9]"))
    assert held.match("approval:42").group(1) == "42"
    for other in ("own", "approval:", "approval:4x", "xapproval:4", "approval:4 "):
        assert not held.match(other), other
    branch = re.search(r"if\s*\(\s*(\w+)\s*\)\s*return\s+approvalCommand\(\{\s*id:\s*(\w+)\[1\]\s*\}\)", body)
    assert branch and branch.group(1) == branch.group(2), body
    assert body.find("approvalCommand(") < body.find("snapshotCancelCommand("), \
        "the approval branch must be decided before the own-delete command"
    assert '"daolab approvals cancel "' in function_body(SNAP, "approvalCommand")
    assert '"daolab snapshot cancel-delete "' in function_body(SNAP, "snapshotCancelCommand")
    render = function_body(SNAP, "renderSnapshots")
    assert "cmdBox(snapshotCommand(s))" in render
    assert "snapshotCancelCommand(" not in render


def test_regular_poll_loads_the_new_panels():
    for name, page, loader in (("user.html", USER, "loadKeysAndSnapshots"),
                               ("admin.html", ADMIN, "loadAdminExtras")):
        js = scripts(page)
        assert not re.search(r"\bpoll\(\s*refresh\s*,", js), \
            f"{name}: poll() keeps the refresh that existed before the views script replaced it"
        calls = re.findall(r"\bpoll\(\s*([^,]+?)\s*,\s*([A-Z_]+)\s*\)", js)
        assert calls == [("() => refresh()", "POLL_MS")], f"{name}: {calls}"
        assert re.search(r"\brefresh\s*=\s*async\s+function\s*\(\)\s*\{[^}]*\b"
                         + loader + r"\(\)", js), f"{name}: refresh does not load the new panels"
        assert js.count("setInterval(") == 2, f"{name}: timer count changed"
        assert js.count('"visibilitychange"') == 1, f"{name}: visibility listener count changed"
        assert re.search(r"\bPOLL_MS = 15000\b", js) and re.search(r"\bFAST_MS = 4000\b", js), name


def test_fix_files_have_lf_line_endings():
    crs = {f: (REPO / f).read_bytes().count(b"\r") for f in FIX_FILES}
    assert not any(crs.values()), f"files with \\r: { {f: n for f, n in crs.items() if n} }"


def test_run_on_grouping_is_generic_and_wired_without_handlers():
    """PR B: X + X-host fold into one row by name alone (no hard-coded use case), and the
    "Run on" select is wired with addEventListener like the other dialog fields."""
    js = scripts(USER)
    assert "tls-proxy" not in re.sub(r"const TARGET_TEXTS = new Map\(\[.*?\]\);", "", USER, flags=re.S), "only the texts table may name a use case"
    assert re.search(r"""\+\s*["']-host["']""", js), "no X + \"-host\" sibling lookup"
    assert re.search(r"""getElementById\(["']rm-target["']\)\.addEventListener\(["']change["']""", js)
    assert '<select id="rm-target"' in USER and '<label for="rm-target">Run TLS on</label>' in USER
