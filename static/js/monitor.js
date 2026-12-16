// Faculty live monitor: snapshot over HTTP, live rows and alerts over a websocket,
// with a polling fallback. Every action is a POST the server audit-logs.
(function () {
  "use strict";
  var root = document.getElementById("monitor");
  if (!root) return;
  var dataUrl = root.getAttribute("data-data-url");
  var actionTpl = root.getAttribute("data-action-url");
  var detailTpl = root.getAttribute("data-detail-url");
  var rows = {};      // student id -> row
  var order = [];
  var filter = "all";
  var socket = null, socketOk = false;
  var STATUS_TEXT = {
    not_started: "not started", waiting: "waiting room", warning: "warning screen", ready: "acknowledged",
    in_progress: "writing", locked: "LOCKED", submitted: "submitted", absent: "absent"
  };
  var PRE = { waiting: true, warning: true, ready: true };
  var ACTIVE = { waiting: true, warning: true, ready: true, in_progress: true, locked: true };
  function matches(row) {
    if (filter === "all") return true;
    if (filter === "pre") return !!PRE[row.status];
    return row.status === filter;
  }

  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = String(text);
    return e;
  }
  function fmt(sec) {
    if (sec <= 0) return "0:00";
    var h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
    return (h ? h + ":" + (m < 10 ? "0" : "") : "") + m + ":" + (s < 10 ? "0" : "") + s;
  }
  function stamp(row) {
    row._deadlineMs = row.deadline ? Date.parse(row.deadline) : 0;
    row._startMs = row.starts_at ? Date.now() + (row.starts_in || 0) * 1000 : 0;
    return row;
  }

  function button(label, action, row, cls) {
    var b = el("button", "btn small " + (cls || ""), label);
    b.type = "button";
    b.setAttribute("data-action", action);
    b.setAttribute("data-student", row.student);
    return b;
  }

  function renderRow(row) {
    var tr = el("tr", row.status);
    tr.setAttribute("data-student", row.student);
    var roll = el("td", "mono");
    var a = el("a", "", row.roll_no);
    a.href = detailTpl.replace("/0/", "/" + row.student + "/");
    roll.appendChild(a);
    tr.appendChild(roll);
    var name = el("td", "", row.name);
    if (row.class) name.appendChild(el("div", "small muted", row["class"]));
    tr.appendChild(name);
    var st = el("td");
    st.appendChild(el("span", "pill " + row.status, STATUS_TEXT[row.status] || row.status));
    if (row.final_warning) st.appendChild(el("span", "pill final", "final warning"));
    if (row.warning_ack_at) st.appendChild(el("div", "small muted", "warning acknowledged " + row.warning_ack_at + (row.warning_ack_late ? " (late)" : "")));
    if (row.submit_reason) st.appendChild(el("div", "small muted", row.submit_reason));
    if (row.recovered && row.status === "submitted") st.appendChild(el("div", "small muted", "was recovered once"));
    if (row.refusal) st.appendChild(el("div", "small viol", "refused: " + row.refusal));
    // The exam page polls every 15 s; a quiet browser was closed, blocked or tampered with.
    if (row.silent) st.appendChild(el("div", "small viol", "browser silent" + (row.last_seen ? " since " + new Date(row.last_seen).toLocaleTimeString("en-IN") : "")));
    tr.appendChild(st);
    tr.appendChild(el("td", "num", row.attempt ? row.answered + "/" + row.total : "–"));
    var left = el("td", "num mono", "–");
    left.setAttribute("data-left", "1");
    tr.appendChild(left);
    tr.appendChild(el("td", "num", row.violations));
    var lv = el("td", "viol");
    if (row.latest_violation) lv.textContent = row.latest_violation.at + " " + row.latest_violation.kind;
    tr.appendChild(lv);
    var pc = el("td", "small", row.pc || "");
    if (row.ip) pc.appendChild(el("div", "muted mono", row.ip));
    tr.appendChild(pc);
    var act = el("td", "actions");
    var live = !!ACTIVE[row.status];
    if (row.status === "locked") act.appendChild(button("Unlock", "unlock", row, "primary"));
    if (row.attestation && !row.allow_unverified && row.status !== "submitted" && row.status !== "absent") act.appendChild(button("Allow unverified device", "allow_unverified", row));
    if (live && !row.allow_move) act.appendChild(button("Allow move", "allow_move", row));
    if (live) act.appendChild(button("Extend", "extend", row));
    if (live) act.appendChild(button("Force submit", "force_submit", row, "danger"));
    if (row.recovery) {
      var rb = button(row.recovery.pending_until ? "New recovery code" : "Issue recovery code", "recovery", row, row.recovery.available ? "" : "");
      if (!row.recovery.available) { rb.disabled = true; rb.title = row.recovery.reason; }
      act.appendChild(rb);
      if (!row.recovery.available) act.appendChild(el("span", "why", row.recovery.reason));
      else if (row.recovery.pending_until) act.appendChild(el("span", "why", "code issued, valid until " + row.recovery.pending_until));
    }
    if (row.allow_move) act.appendChild(el("span", "pill", "move allowed"));
    tr.appendChild(act);
    tr.hidden = !matches(row);
    return tr;
  }

  function renderAll() {
    var body = document.getElementById("rows");
    body.textContent = "";
    if (!order.length) {
      var tr = el("tr"); var td = el("td", "muted", "No students in the selected classes."); td.colSpan = 9; tr.appendChild(td); body.appendChild(tr);
    }
    order.forEach(function (id) { body.appendChild(renderRow(rows[id])); });
    tickTimes();
    renderCounts();
  }

  function upsert(row) {
    stamp(row);
    var existing = rows[row.student];
    rows[row.student] = row;
    if (!existing) { order.push(row.student); order.sort(function (a, b) { return rows[a].roll_no < rows[b].roll_no ? -1 : 1; }); return renderAll(); }
    var old = document.querySelector('#rows tr[data-student="' + row.student + '"]');
    if (old) old.replaceWith(renderRow(row));
    tickTimes();
    renderCounts();
  }

  function renderCounts() {
    var c = {};
    order.forEach(function (id) { var s = rows[id].status; c[s] = (c[s] || 0) + 1; });
    var parts = [];
    ["waiting", "warning", "ready", "in_progress", "locked", "submitted", "not_started", "absent"].forEach(function (k) { if (c[k]) parts.push(c[k] + " " + STATUS_TEXT[k]); });
    document.getElementById("counts").textContent = order.length + " students · " + parts.join(" · ");
  }

  function tickTimes() {
    var now = Date.now();
    document.querySelectorAll("#rows tr[data-student]").forEach(function (tr) {
      var row = rows[tr.getAttribute("data-student")];
      var cell = tr.querySelector("[data-left]");
      if (!row || !cell) return;
      var toStart = Math.round((row._startMs - now) / 1000);
      if (ACTIVE[row.status] && row._startMs && toStart > 0) cell.textContent = "starts in " + fmt(toStart);
      else if (ACTIVE[row.status]) cell.textContent = fmt(Math.max(0, Math.round((row._deadlineMs - now) / 1000)));
      else cell.textContent = "–";
    });
  }

  function load() {
    return fetch(dataUrl, { credentials: "same-origin", cache: "no-store" }).then(function (r) { return r.json(); }).then(function (data) {
      rows = {}; order = [];
      data.rows.forEach(function (row) { rows[row.student] = stamp(row); order.push(row.student); });
      renderAll();
    }).catch(function () { /* keep the last view */ });
  }

  function alertBox(message) {
    var box = el("div", "alert");
    box.appendChild(el("strong", "", new Date().toLocaleTimeString("en-IN")));
    box.appendChild(el("span", "", message));
    var close = el("button", "", "Dismiss");
    close.type = "button";
    close.addEventListener("click", function () { box.remove(); });
    box.appendChild(close);
    document.getElementById("alerts").prepend(box);
    try { // short beep, no audio file needed
      var ctx = new (window.AudioContext || window.webkitAudioContext)();
      var o = ctx.createOscillator(); o.frequency.value = 880; o.connect(ctx.destination); o.start(); o.stop(ctx.currentTime + 0.15);
    } catch (e) { /* audio blocked until the page was clicked */ }
  }

  function setLive(on) {
    socketOk = on;
    document.getElementById("live-dot").classList.toggle("on", on);
    document.getElementById("live-text").textContent = on ? "live" : "reconnecting (polling every 10 s)";
  }

  function connect() {
    var proto = location.protocol === "https:" ? "wss://" : "ws://";
    try { socket = new WebSocket(proto + location.host + root.getAttribute("data-ws")); } catch (e) { setLive(false); return setTimeout(connect, 5000); }
    socket.addEventListener("open", function () { setLive(true); load(); });
    socket.addEventListener("message", function (ev) {
      var msg; try { msg = JSON.parse(ev.data); } catch (e) { return; }
      if (msg.type === "row") upsert(msg.row);
      else if (msg.type === "alert") alertBox(msg.message);
    });
    socket.addEventListener("close", function () { setLive(false); setTimeout(connect, 4000); });
  }

  document.getElementById("rows").addEventListener("click", function (e) {
    var b = e.target.closest("button[data-action]");
    if (!b) return;
    var action = b.getAttribute("data-action"), id = b.getAttribute("data-student"), row = rows[id];
    var payload = { action: action };
    var who = row.roll_no + " " + row.name;
    if (action === "recovery") return openRecovery(row);
    if (action === "extend") {
      var minutes = window.prompt("Extend time for " + who + " by how many minutes?", "5");
      if (!minutes) return;
      payload.minutes = minutes;
    } else if (action === "force_submit") {
      if (!window.confirm("Force submit for " + who + "? This is final and cannot be undone.")) return;
    } else if (action === "allow_unverified") {
      if (!window.confirm("Let " + who + " write without AxonDesk lab-PC verification? This is logged.")) return;
    } else if (action === "allow_move") {
      if (!window.confirm("Allow " + who + " to sign in on another PC? The current PC loses the exam.")) return;
    }
    window.ExamDesk.busy(b, true);
    window.ExamDesk.postForm(actionTpl.replace("/0/", "/" + id + "/"), payload).then(function (res) {
      window.ExamDesk.busy(b, false);
      if (res.row) upsert(res.row);
      if (!res.ok) window.alert(res.error || "Action failed.");
    }).catch(function () { window.ExamDesk.busy(b, false); window.alert("Network error."); });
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
    document.getElementById("rec-who").textContent = row.roll_no + " " + row.name + " · " + (STATUS_TEXT[row.status] || row.status) +
      (row.submit_reason ? " (" + row.submit_reason + ")" : "") + " · " + row.violations + " counted violation(s)";
    document.getElementById("rec-reason").value = "";
    recError("");
    var body = document.getElementById("rec-viols");
    body.textContent = "";
    var loading = el("tr"); var td = el("td", "muted", "Loading…"); td.colSpan = 3; loading.appendChild(td); body.appendChild(loading);
    fetch(detailTpl.replace("/0/", "/" + row.student + "/") + "violations/", { credentials: "same-origin", cache: "no-store" })
      .then(function (r) { return r.json(); }).then(function (data) {
        body.textContent = "";
        if (!data.violations.length) { var tr = el("tr"); var c = el("td", "muted", "None."); c.colSpan = 3; tr.appendChild(c); body.appendChild(tr); }
        data.violations.forEach(function (v) {
          var tr = el("tr");
          tr.appendChild(el("td", "mono", v.at));
          var k = el("td", "", v.kind); if (v.detail) k.appendChild(el("div", "small muted", v.detail)); tr.appendChild(k);
          tr.appendChild(el("td", v.counted ? "" : "muted", v.action));
          body.appendChild(tr);
        });
      }).catch(function () { body.textContent = ""; });
    if (dlg.showModal) dlg.showModal(); else dlg.setAttribute("open", "");
    document.getElementById("rec-reason").focus();
  }
  dlg.addEventListener("click", function (e) {
    if (e.target.closest("[data-close]")) dlg.close();
  });
  document.getElementById("rec-issue").addEventListener("click", function () {
    var b = this, reason = document.getElementById("rec-reason").value.trim();
    if (reason.length < 3) { recError("Enter the reason for the recovery."); document.getElementById("rec-reason").focus(); return; }
    recError("");
    window.ExamDesk.busy(b, true);
    window.ExamDesk.postForm(detailTpl.replace("/0/", "/" + recRow.student + "/") + "recovery/", { reason: reason }).then(function (res) {
      window.ExamDesk.busy(b, false);
      if (res.row) upsert(res.row);
      if (!res.ok) { recError(res.error || "Could not issue a code."); return; }
      document.getElementById("rec-form-view").hidden = true;
      document.getElementById("rec-code-view").hidden = false;
      document.getElementById("rec-code-who").textContent = recRow.roll_no + " " + recRow.name;
      document.getElementById("rec-code").textContent = res.code;
      document.getElementById("rec-expiry").textContent = "One use, for this student only. Valid for " + res.minutes +
        " minutes (until " + res.expires_text + " IST). It is not stored in readable form: if lost, issue a new one.";
      document.getElementById("rec-copy").focus();
    }).catch(function () { window.ExamDesk.busy(b, false); recError("Network error."); });
  });
  document.getElementById("rec-copy").addEventListener("click", function () {
    var b = this, text = document.getElementById("rec-code").textContent;
    var done = function () { b.textContent = "Copied"; setTimeout(function () { b.textContent = "Copy code"; }, 1500); };
    if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(text).then(done, function () {});
  });
  dlg.addEventListener("close", function () { document.getElementById("rec-code").textContent = ""; });

  document.getElementById("filters").addEventListener("click", function (e) {
    var b = e.target.closest("button[data-filter]");
    if (!b) return;
    filter = b.getAttribute("data-filter");
    document.querySelectorAll("#filters button").forEach(function (x) { x.classList.toggle("on", x === b); x.setAttribute("aria-pressed", x === b ? "true" : "false"); });
    renderAll();
  });

  load();
  connect();
  setInterval(tickTimes, 1000);
  setInterval(function () { if (!socketOk) load(); }, 10000);
  setInterval(load, 60000); // also closes expired attempts server-side
})();
