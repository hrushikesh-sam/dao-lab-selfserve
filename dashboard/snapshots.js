/* B-113b: snapshot/key/approval dashboard views (DOM APIs only). */
(function () {
  "use strict";

  function escText(v) { return v == null ? "" : String(v); }

  function make(tag, cls, value) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (value !== undefined) n.textContent = escText(value);
    return n;
  }

  function btn(label, cls, action, data) {
    const b = make("button", cls, label);
    b.type = "button";
    b.dataset.action = action;
    for (const [k, v] of Object.entries(data || {})) b.dataset[k] = String(v);
    return b;
  }

  function badge(label, cls) { return make("span", "badge " + (cls || "b-grey"), label); }
  function cell(node) { const td = document.createElement("td"); td.append(node); return td; }
  function code(value) { return make("code", null, value); }

  function clear(node) { node.replaceChildren(); }

  function emptyRow(tbody, cols, msg) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = cols;
    td.className = "muted";
    td.textContent = msg;
    tr.append(td);
    tbody.append(tr);
  }

  function cmdBox(command) {
    const box = make("div", "cmd-box");
    box.append(make("span", "muted", "CLI: "), code(command));
    return box;
  }

  function approvalCommand(a) {
    return "daolab approvals cancel " + String(a.id);
  }

  function snapshotDeleteCommand(s) {
    return "daolab snapshot delete " + String(s.public_id);
  }

  function snapshotCancelCommand(s) {
    return "daolab snapshot cancel-delete " + String(s.public_id);
  }

  function snapshotCommand(s) {
    const m = /^approval:(\d+)$/.exec(String(s.held_by || ""));
    if (m) return approvalCommand({id: m[1]});
    return s.held_by ? snapshotCancelCommand(s) : snapshotDeleteCommand(s);
  }

  function renderKeys(tbody, rows, opts) {
    clear(tbody);
    if (!rows || rows.length === 0) { emptyRow(tbody, opts && opts.admin ? 6 : 5, "no keys"); return; }
    rows.forEach(k => {
      const tr = document.createElement("tr");
      tr.append(textCell(k.fingerprint), cell(stateBadge(k.state)));
      if (opts && opts.admin) tr.append(textCell(k.username || ""));
      tr.append(textCell(k.created_at || "-"), textCell(k.activated_at || "-"));
      const action = document.createElement("td");
      if (opts && opts.admin && k.state === "pending") {
        action.append(btn("Activate", "act", "activate-key", {id: k.id}));
      } else {
        action.append(make("span", "muted", "-"));
      }
      tr.append(action);
      tbody.append(tr);
    });
  }

  function textCell(value) { return make("td", null, value == null || value === "" ? "-" : value); }

  function stateBadge(state) {
    const map = {active:"b-green", pending:"b-amber", retired:"b-grey", revoked:"b-red",
                 approved:"b-green", rejected:"b-red", cancelled:"b-grey", saved:"b-green",
                 capturing:"b-amber", failed:"b-red"};
    return badge(state, map[state] || "b-grey");
  }

  function renderSnapshots(tbody, rows) {
    clear(tbody);
    if (!rows || rows.length === 0) { emptyRow(tbody, 6, "no snapshots"); return; }
    rows.forEach(s => {
      const tr = document.createElement("tr");
      const held = document.createElement("td");
      if (s.held_by) {
        held.append(badge("held", "b-amber"), document.createTextNode(" "));
        held.append(make("span", null, s.held_by === "own" ? "by you" : s.held_by === "admin" ? "by admin" : "by " + String(s.held_by)));
        if (s.delete_after) held.append(make("div", "muted", "until " + String(s.delete_after)));
      } else {
        held.append(make("span", "muted", "no"));
      }
      const action = document.createElement("td");
      if (s.state === "saved") {
        if (s.held_by === "admin") {
          action.append(make("span", "muted", "admin hold (owner may cancel): "));
        }
        action.append(cmdBox(snapshotCommand(s)));
      } else {
        action.append(make("span", "muted", "-"));
      }
      tr.append(textCell(s.public_id), textCell(s.setup || "-"), textCell(s.created_at || "-"),
                cell(stateBadge(s.state)), held, action);
      tbody.append(tr);
    });
  }

  function renderMyApprovals(tbody, rows) {
    clear(tbody);
    if (!rows || rows.length === 0) { emptyRow(tbody, 5, "no approvals"); return; }
    rows.forEach(a => {
      const tr = document.createElement("tr");
      const action = document.createElement("td");
      if (a.state === "approved" && !a.executed_at) {
        action.append(cmdBox(approvalCommand(a)));
      } else {
        action.append(make("span", "muted", "-"));
      }
      tr.append(textCell(String(a.id)), textCell(a.action), textCell(a.target_ref),
                cell(stateBadge(a.state)), action);
      tbody.append(tr);
    });
  }

  function renderAdminApprovals(tbody, rows, meId) {
    clear(tbody);
    if (!rows || rows.length === 0) { emptyRow(tbody, 7, "no approvals"); return; }
    rows.forEach(a => {
      const tr = document.createElement("tr");
      const action = document.createElement("td");
      const mine = meId != null && a.requested_by === meId;
      if (a.state === "pending") {
        const approve = btn("Approve", "act", "approve-approval", {id: a.id});
        const reject = btn("Reject", "act secondary", "reject-approval", {id: a.id});
        if (mine) {
          approve.disabled = true; reject.disabled = true;
          approve.title = "you cannot approve your own request";
          reject.title = "you cannot reject your own request";
          action.append(approve, document.createTextNode(" "), reject, document.createTextNode(" "),
                        make("span", "muted", "requested by you"));
        } else {
          action.append(approve, document.createTextNode(" "), reject);
        }
      } else {
        action.append(make("span", "muted", "-"));
      }
      tr.append(textCell(String(a.id)), textCell(a.action), textCell(a.target_ref),
                textCell(String(a.requested_by)), textCell(a.decided_by == null ? "-" : String(a.decided_by)),
                cell(stateBadge(a.state)), action);
      tbody.append(tr);
    });
  }

  function renderSetupSnapshotControls(container, setupName, enabled) {
    clear(container);
    const box = make("div", "snapshot-flag");
    box.append(make("span", "muted", "Snapshots: "));
    if (enabled === true) box.append(badge("enabled", "b-green"));
    else if (enabled === false) box.append(badge("disabled", "b-grey"));
    else box.append(badge("unknown", "b-grey"));
    box.append(document.createTextNode(" "));
    box.append(btn("Enable", "act secondary", "set-snapshot-flag", {name: setupName, enabled: "true"}));
    box.append(document.createTextNode(" "));
    box.append(btn("Disable", "act secondary", "set-snapshot-flag", {name: setupName, enabled: "false"}));
    box.append(make("div", "muted", "Disable is refused while in-use reservations have save_snapshot=1 (drain first)."));
    container.append(box);
  }

  function renderQuarantineResidue(container, dirtyRows) {
    clear(container);
    if (!dirtyRows || dirtyRows.length === 0) {
      container.append(make("span", "muted", "no residue"));
      return;
    }
    const list = document.createElement("ul");
    list.className = "residue-list";
    dirtyRows.forEach(d => {
      const li = document.createElement("li");
      const residue = d.residue || "no residue recorded";
      li.append(make("span", null, "#" + String(d.id) + " " + String(d.user || "") + " (" + String(d.state || "") + "): "));
      li.append(code(residue));
      const kind = residueKind(residue);
      if (kind) li.append(document.createTextNode(" "), badge(kind, "b-red"));
      list.append(li);
    });
    container.append(list);
  }

  function residueKind(residue) {
    const r = String(residue || "");
    if (r.indexOf("home:lab") >= 0) return "home:lab";
    if (r.indexOf("restore_incomplete:") >= 0) return "restore_incomplete";
    const m = r.match(/tripwire:([^:\s]+):(\d+)/);
    if (m) return "tripwire:" + m[1] + ":" + m[2];
    if (r.indexOf("tripwire:") >= 0) return "tripwire";
    return null;
  }

  window.DaolabViews = {
    renderKeys, renderSnapshots, renderMyApprovals, renderAdminApprovals,
    renderSetupSnapshotControls, renderQuarantineResidue, residueKind, cmdBox
  };
})();
