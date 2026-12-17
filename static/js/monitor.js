// Live monitor (invigilator view): snapshot over HTTP, live rows and alerts over a
// websocket, polling fallback. Every action is a POST the server audit-logs.
(function () {
  "use strict";
  var root = document.getElementById("monitor");
  if (!root) return;
  var X = window.ExamDesk, el = X.el, icon = X.icon;
  var dataUrl = root.getAttribute("data-data-url");
  var actionTpl = root.getAttribute("data-action-url");
  var detailTpl = root.getAttribute("data-detail-url");
  var MOBILE = root.getAttribute("data-mobile") === "1";
  var proctorTpl = root.getAttribute("data-proctor-url");
  var CAMERA = {
    on: ["Camera on", "ok"], off: ["Camera off", "danger"], denied: ["Camera blocked", "danger"],
    unavailable: ["No camera", "danger"], silent: ["No camera report", "warn"], "": ["Camera not started", "muted"]
  };
  var rows = {}, order = [], filter = "all", query = "";
  var socketOk = false;
  var STATUS = {
    not_started: ["Not started", "muted"], waiting: ["Waiting room", "plain"], warning: ["Warning screen", "warn"], ready: ["Acknowledged", "plain"],
    in_progress: ["Writing", "info"], locked: ["Locked", "danger"], submitted: ["Submitted", "ok"], absent: ["Absent", "muted"]
  };
  var PRE = { waiting: true, warning: true, ready: true };
  var ACTIVE = { waiting: true, warning: true, ready: true, in_progress: true, locked: true };

  function attention(row) {
    if (row.status === "locked" || row.silent || row.final_warning) return true;
    if (row.refusal && row.status !== "submitted") return true;
    if (row.mobile && (row.status === "in_progress" || row.status === "ready") && row.camera !== "on") return true;
    return !!(row.attestation && ACTIVE[row.status] && row.pc === "not verified");
  }
  function matches(row) {
    if (query) {
      var hay = (row.roll_no + " " + row.name + " " + (row.pc || "") + " " + (row["class"] || "") + " " + (row.camera ? "camera " + row.camera : "")).toLowerCase();
      if (hay.indexOf(query) < 0) return false;
    }
    if (filter === "all") return true;
    if (filter === "pre") return !!PRE[row.status];
    if (filter === "attention") return attention(row);
    return row.status === filter;
  }
  function fmt(sec) {
    if (sec <= 0) return "0:00";
    var h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
    return (h ? h + ":" + (m < 10 ? "0" : "") : "") + m + ":" + (s < 10 ? "0" : "") + s;
  }
  function ago(iso) {
    if (!iso) return "–";
    var s = Math.max(0, Math.round((Date.now() - Date.parse(iso)) / 1000));
    if (s < 60) return s + " s ago";
    if (s < 3600) return Math.floor(s / 60) + " min ago";
    return new Date(iso).toLocaleTimeString("en-IN", { hour: "2-digit", minute: "2-digit" });
  }
  function stamp(row) {
    row._deadlineMs = row.deadline ? Date.parse(row.deadline) : 0;
    row._startMs = row.starts_at ? Date.now() + (row.starts_in || 0) * 1000 : 0;
    return row;
  }
  function pill(text, tone) { return el("span", "status " + (tone || "plain"), text); }
  function sub(text, cls) { return el("span", "sub" + (cls ? " " + cls : ""), text); }
  function td(label, cls) { var c = el("td", cls || ""); if (label) c.setAttribute("data-label", label); return c; }
  function button(label, action, row, cls) {
    var b = el("button", "btn sm " + (cls || ""), label);
    b.type = "button";
    b.setAttribute("data-action", action);
    b.setAttribute("data-student", row.student);
    return b;
  }

  function renderRow(row) {
    var tr = el("tr");
    tr.setAttribute("data-student", row.student);
    if (attention(row)) tr.classList.add("attention");
    var who = td("Student");
    var a = el("a", "row-link", row.name);
    a.href = detailTpl.replace("/0/", "/" + row.student + "/");
    who.appendChild(a);
    who.appendChild(sub(row.roll_no + (row["class"] ? " · " + row["class"] : ""), "mono"));
    tr.appendChild(who);

    var st = td("Status");
    var box = el("div", "stack-cell");
    var s = STATUS[row.status] || [row.status, "plain"];
    box.appendChild(pill(s[0], s[1]));
    if (row.final_warning) box.appendChild(pill("Final warning", "danger"));
    if (row.warning_ack_at && (PRE[row.status] || row.warning_ack_late)) box.appendChild(sub("acknowledged " + row.warning_ack_at + (row.warning_ack_late ? " (late)" : "")));
    if (row.recovered && row.status === "submitted") box.appendChild(sub("recovered once"));
    if (row.refusal) box.appendChild(sub("sign-in refused: " + row.refusal.replace(/_/g, " "), "danger"));
    if (row.silent) box.appendChild(sub("browser silent" + (row.last_seen ? " since " + new Date(row.last_seen).toLocaleTimeString("en-IN") : ""), "danger"));
    st.appendChild(box);
    tr.appendChild(st);

    tr.appendChild(td("Answered", "num")).textContent = row.attempt ? row.answered + " / " + row.total : "–";
    var left = td("Time left", "num mono");
    left.setAttribute("data-left", "1");
    tr.appendChild(left);
    var seen = td("Last activity", "nowrap");
    seen.setAttribute("data-seen", "1");
    tr.appendChild(seen);
    var v = td("Violations");
    var vs = el("div", "stack-cell");
    vs.appendChild(row.violations ? pill(String(row.violations), row.violations > 1 ? "danger" : "warn") : el("span", "muted", "0"));
    if (row.latest_violation) vs.appendChild(sub(row.latest_violation.at + " " + row.latest_violation.kind));
    v.appendChild(vs);
    tr.appendChild(v);
    var pc = td(row.mobile ? "Camera" : "Lab PC");
    if (row.mobile) {
      // The whole cell opens the camera panel (latest snapshot, timeline, lock controls).
      var cam = el(row.attempt ? "button" : "div", "cam-cell");
      if (row.attempt) {
        cam.type = "button";
        cam.setAttribute("data-action", "proctoring");
        cam.setAttribute("data-student", row.student);
        cam.setAttribute("aria-label", "Camera and violations for " + row.roll_no);
      }
      if (row.snapshot) {
        var img = el("img", "snap-thumb");
        img.src = row.snapshot.url;
        img.alt = "Latest snapshot of " + row.roll_no + " at " + row.snapshot.at;
        img.loading = "lazy";
        cam.appendChild(img);
      }
      var cs = el("div", "stack-cell");
      var c = row.attempt && row.status !== "submitted" ? (CAMERA[row.camera] || [row.camera, "plain"]) : null;
      if (c) cs.appendChild(pill(c[0], c[1]));
      var notes = [];
      if (row.proctor_flags) notes.push(row.proctor_flags + " flag" + (row.proctor_flags === 1 ? "" : "s"));
      if (row.face_tracking === "unavailable") notes.push("no tracking");
      if (notes.length) cs.appendChild(sub(notes.join(" · "), row.face_tracking === "unavailable" ? "danger" : ""));
      if (!row.attempt) cs.appendChild(el("span", "muted", "–"));
      cam.appendChild(cs);
      pc.appendChild(cam);
      pc.title = (row.pc && row.pc !== "phone" ? row.pc : "Phone") + (row.ip ? " · " + row.ip : "");
    } else if (row.pc === "not verified") pc.appendChild(pill("Not verified", "warn"));
    else if (row.pc === "verification waived") pc.appendChild(pill("Waived", "warn"));
    else if (row.pc && row.pc !== "not required") { pc.appendChild(el("span", "mono", row.pc)); if (row.attestation) pc.appendChild(sub("verified")); }
    else pc.appendChild(el("span", "muted", row.pc ? "Not required" : "–"));
    if (row.ip && !row.mobile) pc.appendChild(sub(row.ip, "mono"));  // mobile: device and address are in the tooltip
    tr.appendChild(pc);
    var sb = td("Submitted", "nowrap");
    if (row.submitted_at) { sb.appendChild(el("span", "mono", row.submitted_at)); sb.appendChild(sub(row.submit_reason)); }
    else sb.appendChild(el("span", "muted", "–"));
    tr.appendChild(sb);

    var act = td("", "actions");
    var wrap = el("div", "row-actions");
    var live = !!ACTIVE[row.status];
    if (row.status === "locked") wrap.appendChild(button("Unlock", "unlock", row, "primary"));
    if (row.recovery) {
      var rb = button(row.recovery.pending_until ? "New code" : "Recovery code", "recovery", row);
      if (!row.recovery.available) { rb.disabled = true; rb.title = row.recovery.reason; }
      wrap.appendChild(rb);
    }
    // Less frequent actions live in a compact per-row menu.
    var more = [];
    if (row.mobile && row.attempt) more.push(["Camera and violations", "proctoring", ""]);
    if (live) more.push(["Extend time", "extend", ""]);
    if (live && !row.allow_move) more.push(["Allow move to another PC", "allow_move", ""]);
    if (row.attestation && !row.allow_unverified && row.status !== "submitted" && row.status !== "absent") more.push(["Allow unverified PC", "allow_unverified", ""]);
    if (live) more.push(["Force submit", "force_submit", "danger"]);
    if (more.length) {
      var holder = el("div", "has-menu");
      var mb = el("button", "btn sm", "Actions");
      mb.type = "button";
      mb.setAttribute("aria-haspopup", "true");
      mb.setAttribute("aria-expanded", "false");
      mb.setAttribute("data-row-menu", "");
      mb.setAttribute("aria-label", "Actions for " + row.roll_no);
      mb.appendChild(icon("chevron-down"));
      var menu = el("div", "menu");
      menu.hidden = true;
      more.forEach(function (m) {
        var item = el("button", "menu-item" + (m[2] ? " text-danger" : ""), m[0]);
        item.type = "button";
        item.setAttribute("data-action", m[1]);
        item.setAttribute("data-student", row.student);
        menu.appendChild(item);
      });
      holder.appendChild(mb);
      holder.appendChild(menu);
      wrap.appendChild(holder);
    }
    act.appendChild(wrap);
    if (row.allow_move) act.appendChild(sub("move allowed"));
    if (row.recovery && row.recovery.available && row.recovery.pending_until) act.appendChild(sub("code valid until " + row.recovery.pending_until));
    tr.appendChild(act);
    tr.hidden = !matches(row);
    return tr;
  }

  function renderAll() {
    var body = document.getElementById("rows");
    body.textContent = "";
    if (!order.length) {
      var tr = el("tr"), c = el("td"); c.colSpan = 9;
      var e = el("div", "empty"); e.appendChild(icon("students")); e.appendChild(el("strong", "", "No students in the selected classes"));
      c.appendChild(e); tr.appendChild(c); body.appendChild(tr);
    }
    order.forEach(function (id) { body.appendChild(renderRow(rows[id])); });
    afterRender();
  }
  function afterRender() {
    tickTimes();
    renderCounts();
    var body = document.getElementById("rows");
    var shown = body.querySelectorAll("tr[data-student]:not([hidden])").length;
    var none = body.querySelector("tr[data-none]");
    if (order.length && !shown && !none) {
      var tr = el("tr"), c = el("td"); c.colSpan = 9; tr.setAttribute("data-none", "1");
      var e = el("div", "empty compact"); e.appendChild(el("strong", "", "No student matches")); e.appendChild(el("p", "", "Change the search or the filter."));
      c.appendChild(e); tr.appendChild(c); body.appendChild(tr);
    } else if (shown && none) none.remove();
  }
  function upsert(row) {
    stamp(row);
    var existing = rows[row.student];
    rows[row.student] = row;
    if (!existing) { order.push(row.student); order.sort(function (a, b) { return rows[a].roll_no < rows[b].roll_no ? -1 : 1; }); return renderAll(); }
    var old = document.querySelector('#rows tr[data-student="' + row.student + '"]');
    if (old) old.replaceWith(renderRow(row));
    afterRender();
  }
  function renderCounts() {
    var c = { all: order.length, attention: 0, pre: 0 };
    order.forEach(function (id) {
      var r = rows[id];
      c[r.status] = (c[r.status] || 0) + 1;
      if (PRE[r.status]) c.pre++;
      if (attention(r)) c.attention++;
    });
    var set = function (k, v) { var x = root.querySelector('[data-sum="' + k + '"]'); if (x) x.textContent = v; };
    set("total", c.all);
    set("attempting", (c.in_progress || 0) + (c.locked || 0));
    set("submitted", c.submitted || 0);
    set("yet", (c.not_started || 0) + (c.absent || 0));
    set("attention", c.attention);
    set("pre", c.pre);
    root.querySelectorAll("[data-n]").forEach(function (n) { var k = n.getAttribute("data-n"); n.textContent = c[k] || 0; });
  }
  function tickTimes() {
    var now = Date.now();
    document.querySelectorAll("#rows tr[data-student]").forEach(function (tr) {
      var row = rows[tr.getAttribute("data-student")];
      if (!row) return;
      var cell = tr.querySelector("[data-left]");
      var toStart = Math.round((row._startMs - now) / 1000);
      if (ACTIVE[row.status] && row._startMs && toStart > 0) cell.textContent = "starts " + fmt(toStart);
      else if (ACTIVE[row.status]) cell.textContent = fmt(Math.max(0, Math.round((row._deadlineMs - now) / 1000)));
      else cell.textContent = "–";
      tr.querySelector("[data-seen]").textContent = row.status === "submitted" || !row.attempt ? "–" : ago(row.last_seen);
    });
  }
  function load() {
    return fetch(dataUrl, { credentials: "same-origin", cache: "no-store" }).then(function (r) { return r.json(); }).then(function (data) {
      rows = {}; order = [];
      data.rows.forEach(function (row) { rows[row.student] = stamp(row); order.push(row.student); });
      renderAll();
    }).catch(function () { /* keep the last view */ });
  }

  // Suspicious-activity alerts: a row in the page plus a short tone.
  function alertBox(message) {
    var box = el("div", "alert-row");
    box.appendChild(icon("alert"));
    box.appendChild(el("time", "", new Date().toLocaleTimeString("en-IN")));
    box.appendChild(el("span", "msg", message));
    var close = el("button", "icon-button"); close.type = "button"; close.setAttribute("aria-label", "Dismiss alert"); close.appendChild(icon("x", "sm"));
    close.addEventListener("click", function () { box.remove(); });
    box.appendChild(close);
    var list = document.getElementById("alerts");
    list.prepend(box);
    while (list.children.length > 6) list.lastChild.remove();
    try {
      var ctx = new (window.AudioContext || window.webkitAudioContext)();
      var o = ctx.createOscillator(); o.frequency.value = 880; o.connect(ctx.destination); o.start(); o.stop(ctx.currentTime + 0.15);
    } catch (e) { /* audio blocked until the page was clicked */ }
  }
  function setLive(on) {
    socketOk = on;
    var t = document.getElementById("live-text");
    t.classList.toggle("on", on);
    t.textContent = on ? "Live" : "Reconnecting · polling every 10 s";
  }
  function connect() {
    var proto = location.protocol === "https:" ? "wss://" : "ws://";
    var socket;
    try { socket = new WebSocket(proto + location.host + root.getAttribute("data-ws")); } catch (e) { setLive(false); return setTimeout(connect, 5000); }
    socket.addEventListener("open", function () { setLive(true); load(); });
    socket.addEventListener("message", function (ev) {
      var msg; try { msg = JSON.parse(ev.data); } catch (e) { return; }
      if (msg.type === "row") upsert(msg.row);
      else if (msg.type === "alert") alertBox(msg.message);
    });
    socket.addEventListener("close", function () { setLive(false); setTimeout(connect, 4000); });
  }

  function post(b, id, payload) {
    X.busy(b, true);
    return X.postForm(actionTpl.replace("/0/", "/" + id + "/"), payload).then(function (res) {
      X.busy(b, false);
      if (res.row) upsert(res.row);
      if (!res.ok) X.toast(res.error || "Action failed.", "error");
      else X.toast(DONE[payload.action] ? DONE[payload.action](rows[id]) : "Done.", "success");
    }).catch(function () { X.busy(b, false); X.toast("Network error. Try again.", "error"); });
  }
  var DONE = {
    unlock: function (r) { return r.roll_no + " unlocked."; },
    extend: function (r) { return "Time extended for " + r.roll_no + "."; },
    allow_move: function (r) { return r.roll_no + " may now sign in on another PC."; },
    allow_unverified: function (r) { return r.roll_no + " may write without lab-PC verification."; },
    force_submit: function (r) { return r.roll_no + " submitted."; }
  };
  var openRowMenu = null;
  function closeRowMenu(focus) {
    if (!openRowMenu) return;
    openRowMenu.menu.hidden = true;
    openRowMenu.button.setAttribute("aria-expanded", "false");
    if (focus) openRowMenu.button.focus();
    openRowMenu = null;
  }
  document.addEventListener("click", function (e) { if (openRowMenu && !openRowMenu.menu.parentNode.contains(e.target)) closeRowMenu(false); });
  document.addEventListener("keydown", function (e) { if (e.key === "Escape" && openRowMenu) { e.preventDefault(); closeRowMenu(true); } });
  document.getElementById("rows").addEventListener("click", function (e) {
    var toggle = e.target.closest("button[data-row-menu]");
    if (toggle) {
      var menu = toggle.nextElementSibling, wasOpen = openRowMenu && openRowMenu.menu === menu;
      closeRowMenu(false);
      if (!wasOpen) {
        menu.hidden = false;
        toggle.setAttribute("aria-expanded", "true");
        openRowMenu = { menu: menu, button: toggle };
        menu.classList.remove("up");
        var wrapBox = toggle.closest(".table-wrap").getBoundingClientRect();
        if (menu.getBoundingClientRect().bottom > wrapBox.bottom - 4 && toggle.getBoundingClientRect().top - wrapBox.top > menu.offsetHeight) menu.classList.add("up");
        var first = menu.querySelector("button"); if (first) first.focus();
      }
      return;
    }
    var b = e.target.closest("button[data-action]");
    if (b) closeRowMenu(false);
    if (!b || b.disabled) return;
    var action = b.getAttribute("data-action"), id = b.getAttribute("data-student"), row = rows[id];
    var who = row.roll_no + " · " + row.name;
    if (action === "recovery") return openRecovery(row);
    if (action === "proctoring") return openProctor(row);
    if (action === "unlock") return post(b, id, { action: action });
    if (action === "extend") {
      return X.dialog({
        eyebrow: who, title: "Extend time", confirm: "Extend",
        body: "Adds minutes to this student's clock only. The change is audit-logged.",
        input: { label: "Minutes", type: "number", value: "5", min: 1, max: 180, help: "1 to 180 minutes",
          validate: function (v) { var n = parseInt(v, 10); return n >= 1 && n <= 180 ? "" : "Enter 1 to 180 minutes."; } }
      }).then(function (v) { if (v) post(b, id, { action: action, minutes: v }); });
    }
    var text = {
      force_submit: ["Force submit", "Submit " + who + "'s examination now? This is final and cannot be undone.", "Force submit", true],
      allow_unverified: ["Allow unverified PC", "Let " + who + " write without AxonDesk lab-PC verification (and without the authorised-PC check)? This is audit-logged.", "Allow", false],
      allow_move: ["Allow move to another PC", "Allow " + who + " to sign in on another PC? The current PC loses the examination.", "Allow move", false]
    }[action];
    X.confirm({ eyebrow: who, title: text[0], body: text[1], confirm: text[2], danger: text[3] }).then(function (ok) { if (ok) post(b, id, { action: action }); });
  });

  // ------------------------------------------------------------------ recovery code dialog
  var dlg = document.getElementById("recovery-dialog");
  var recRow = null;
  function recError(text) {
    var e = document.getElementById("rec-error");
    e.textContent = text || ""; e.hidden = !text;
    document.getElementById("rec-reason").setAttribute("aria-invalid", text ? "true" : "false");
  }
  function openRecovery(row) {
    recRow = row;
    document.getElementById("rec-form-view").hidden = false;
    document.getElementById("rec-code-view").hidden = true;
    document.getElementById("rec-who").textContent = row.roll_no + " · " + row.name + " · " + (STATUS[row.status] || [row.status])[0] +
      (row.submit_reason ? " (" + row.submit_reason + ")" : "") + " · " + row.violations + " counted violation(s)";
    document.getElementById("rec-reason").value = "";
    recError("");
    var body = document.getElementById("rec-viols");
    body.textContent = "";
    var loading = el("tr"), lc = el("td", "muted", "Loading…"); lc.colSpan = 3; loading.appendChild(lc); body.appendChild(loading);
    fetch(detailTpl.replace("/0/", "/" + row.student + "/") + "violations/", { credentials: "same-origin", cache: "no-store" })
      .then(function (r) { return r.json(); }).then(function (data) {
        body.textContent = "";
        if (!data.violations.length) { var tr = el("tr"), c = el("td", "muted", "None."); c.colSpan = 3; tr.appendChild(c); body.appendChild(tr); }
        data.violations.forEach(function (v) {
          var tr = el("tr");
          tr.appendChild(el("td", "mono", v.at));
          var k = el("td", "", v.kind); if (v.detail) k.appendChild(sub(v.detail)); tr.appendChild(k);
          tr.appendChild(el("td", v.counted ? "" : "muted", v.action));
          body.appendChild(tr);
        });
      }).catch(function () { body.textContent = ""; });
    dlg.showModal();
    document.getElementById("rec-reason").focus();
  }
  dlg.addEventListener("click", function (e) { if (e.target.closest("[data-close]") || e.target === dlg) dlg.close(); });
  document.getElementById("rec-issue").addEventListener("click", function () {
    var b = this, reason = document.getElementById("rec-reason").value.trim();
    if (reason.length < 3) { recError("Enter the reason for the recovery."); document.getElementById("rec-reason").focus(); return; }
    recError("");
    X.busy(b, true);
    X.postForm(detailTpl.replace("/0/", "/" + recRow.student + "/") + "recovery/", { reason: reason }).then(function (res) {
      X.busy(b, false);
      if (res.row) upsert(res.row);
      if (!res.ok) { recError(res.error || "Could not issue a code."); return; }
      document.getElementById("rec-form-view").hidden = true;
      document.getElementById("rec-code-view").hidden = false;
      document.getElementById("rec-code-who").textContent = recRow.roll_no + " " + recRow.name;
      document.getElementById("rec-code").textContent = res.code;
      document.getElementById("rec-expiry").textContent = "One use, for this student only. Valid for " + res.minutes +
        " minutes (until " + res.expires_text + " IST). It is not stored in readable form: if lost, issue a new one.";
      document.getElementById("rec-copy").focus();
    }).catch(function () { X.busy(b, false); recError("Network error."); });
  });
  document.getElementById("rec-copy").addEventListener("click", function () {
    var b = this, text = document.getElementById("rec-code").textContent;
    var done = function () { b.textContent = "Copied"; setTimeout(function () { b.textContent = "Copy code"; }, 1500); };
    if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(text).then(done, function () {});
  });
  dlg.addEventListener("close", function () { document.getElementById("rec-code").textContent = ""; });

  // ------------------------------------------------------------------ camera proctoring (mobile exams)
  var prDlg = document.getElementById("proctor-dialog");
  var prRow = null;
  function showSnap(s) {
    var img = document.getElementById("pr-image");
    img.hidden = !s;
    if (s) { img.src = s.url; img.alt = "Snapshot at " + s.at + (s.kind_label ? ", " + s.kind_label : ""); }
    document.getElementById("pr-caption").textContent = s ? s.at + " IST · " + s.reason + (s.kind_label ? " · " + s.kind_label : "") + " · deleted " + s.expires : "No snapshot yet.";
    document.querySelectorAll("#pr-strip button").forEach(function (b) { b.setAttribute("aria-pressed", s && b.getAttribute("data-id") === String(s.id) ? "true" : "false"); });
  }
  function paintProctorStatus(row) {
    var st = document.getElementById("pr-status");
    st.textContent = "";
    var s = STATUS[row.status] || [row.status, "plain"];
    st.appendChild(pill(s[0], s[1]));
    if (row.status !== "submitted") { var c = CAMERA[row.camera] || [row.camera, "plain"]; st.appendChild(pill(c[0], c[1])); }
    if (row.final_warning) st.appendChild(pill("Final warning", "danger"));
    st.appendChild(el("span", "muted small", row.violations + " counted violation(s) · " + (row.pc || "phone")));
    document.getElementById("pr-unlock").hidden = row.status !== "locked";
    var rb = document.getElementById("pr-recovery");
    rb.hidden = !row.recovery;
    rb.disabled = !(row.recovery && row.recovery.available);
    rb.title = row.recovery && !row.recovery.available ? row.recovery.reason : "";
  }
  function openProctor(row) {
    if (!prDlg) return;
    prRow = row;
    document.getElementById("pr-who").textContent = row.roll_no + " · " + row.name + (row["class"] ? " · " + row["class"] : "");
    document.getElementById("pr-detail").href = detailTpl.replace("/0/", "/" + row.student + "/");
    paintProctorStatus(row);
    var strip = document.getElementById("pr-strip"), line = document.getElementById("pr-timeline");
    strip.textContent = ""; line.textContent = "";
    line.appendChild(el("li", "muted", "Loading…"));
    showSnap(null);
    prDlg.showModal();
    fetch(proctorTpl.replace("/0/", "/" + row.student + "/"), { credentials: "same-origin", cache: "no-store" })
      .then(function (r) { return r.json(); }).then(function (data) {
        if (data.row) { upsert(data.row); prRow = rows[row.student]; paintProctorStatus(prRow); }
        line.textContent = "";
        if (!data.timeline.length) line.appendChild(el("li", "muted", "Nothing recorded yet."));
        data.timeline.forEach(function (t) {
          var li = el("li", "t-" + t.tone);
          li.appendChild(el("time", "", t.time));
          var what = el("div", "what");
          what.appendChild(el("strong", "", (t.type === "violation" ? "Violation: " : t.type === "event" ? "Flag: " : "") + t.label));
          if (t.detail) what.appendChild(el("span", "sub", t.detail));
          if (t.result) what.appendChild(el("span", "sub", t.result));
          li.appendChild(what);
          line.appendChild(li);
        });
        line.scrollTop = line.scrollHeight;
        data.snapshots.forEach(function (s) {
          var b = el("button");
          b.type = "button";
          b.setAttribute("data-id", s.id);
          b.setAttribute("aria-label", "Snapshot at " + s.at + (s.kind_label ? ", " + s.kind_label : ""));
          var img = el("img"); img.src = s.url; img.alt = ""; img.loading = "lazy";
          b.appendChild(img);
          b.appendChild(el("span", "tag" + (s.kind ? " flag" : ""), s.at));
          b.addEventListener("click", function () { showSnap(s); });
          strip.appendChild(b);
        });
        showSnap(data.snapshots[0] || null);
      }).catch(function () { line.textContent = ""; line.appendChild(el("li", "muted", "Could not load. Try again.")); });
  }
  if (prDlg) {
    prDlg.addEventListener("click", function (e) { if (e.target.closest("[data-close]") || e.target === prDlg) prDlg.close(); });
    document.getElementById("pr-unlock").addEventListener("click", function () {
      var b = this, row = prRow;
      post(b, row.student, { action: "unlock" }).then(function () { if (rows[row.student]) paintProctorStatus(rows[row.student]); });
    });
    document.getElementById("pr-recovery").addEventListener("click", function () { var row = rows[prRow.student]; prDlg.close(); openRecovery(row); });
  }

  // ------------------------------------------------------------------ search and filter
  document.getElementById("filters").addEventListener("click", function (e) {
    var b = e.target.closest("button[data-filter]");
    if (!b) return;
    filter = b.getAttribute("data-filter");
    document.querySelectorAll("#filters button").forEach(function (x) { x.setAttribute("aria-pressed", x === b ? "true" : "false"); });
    renderAll();
  });
  var search = document.getElementById("mon-search");
  search.addEventListener("input", function () { query = search.value.trim().toLowerCase(); renderAll(); });

  load();
  connect();
  setInterval(tickTimes, 1000);
  setInterval(function () { if (!socketOk) load(); }, 10000);
  setInterval(load, 60000);
})();
