"""B-113b: dashboard snapshot/key/approval/tripwire views (static + lint)."""
import json
import re
from pathlib import Path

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
