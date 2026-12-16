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
  var STATUS_TEXT = { not_started: "not started", in_progress: "writing", locked: "LOCKED", submitted: "submitted", absent: "absent" };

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
    if (row.submit_reason) st.appendChild(el("div", "small muted", row.submit_reason));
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
    var live = row.status === "in_progress" || row.status === "locked";
    if (row.status === "locked") act.appendChild(button("Unlock", "unlock", row, "primary"));
    if (row.attestation && !row.allow_unverified && row.status !== "submitted" && row.status !== "absent") act.appendChild(button("Allow unverified device", "allow_unverified", row));
    if (live && !row.allow_move) act.appendChild(button("Allow move", "allow_move", row));
    if (live) act.appendChild(button("Extend", "extend", row));
    if (live) act.appendChild(button("Force submit", "force_submit", row, "danger"));
    if (row.allow_move) act.appendChild(el("span", "pill", "move allowed"));
    tr.appendChild(act);
    tr.hidden = filter !== "all" && row.status !== filter;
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
    ["in_progress", "locked", "submitted", "not_started", "absent"].forEach(function (k) { if (c[k]) parts.push(c[k] + " " + STATUS_TEXT[k]); });
    document.getElementById("counts").textContent = order.length + " students · " + parts.join(" · ");
  }

  function tickTimes() {
    var now = Date.now();
    document.querySelectorAll("#rows tr[data-student]").forEach(function (tr) {
      var row = rows[tr.getAttribute("data-student")];
      var cell = tr.querySelector("[data-left]");
      if (!row || !cell) return;
      if (row.status === "in_progress" || row.status === "locked") cell.textContent = fmt(Math.max(0, Math.round((row._deadlineMs - now) / 1000)));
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
