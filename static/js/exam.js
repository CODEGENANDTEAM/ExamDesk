// ExamDesk exam page.
//
// The server is the authority: it holds the paper, the answers, the clock and
// the violation policy. This script shows one question at a time, autosaves
// every change (with an offline retry queue), and reports integrity events.
// Nothing here can unlock an exam or undo a submit.
(function () {
  "use strict";

  var root = document.getElementById("exam");
  if (!root) return;

  // The visible height, measured. Android browsers often report 100vh / 100dvh taller than what
  // is on screen (address bar, system navigation bar, older Chrome or in-app browsers), so the
  // bottom bar with Next / Previous ended up below the screen there while iPhones were fine.
  // --exam-vh is the real visible height; the CSS uses it before 100dvh.
  function setVisibleHeight() {
    var vv = window.visualViewport;
    var h = Math.round(vv ? vv.height : window.innerHeight);
    if (h > 0) document.documentElement.style.setProperty("--exam-vh", h + "px");
    // Phones: the Next / Previous bar is fixed to the bottom; keep the question clear of it.
    var foot = root.querySelector(".q-foot");
    if (foot && foot.offsetHeight) document.documentElement.style.setProperty("--qfoot-h", foot.offsetHeight + "px");
  }
  setVisibleHeight();
  window.addEventListener("resize", setVisibleHeight);
  window.addEventListener("orientationchange", function () { setTimeout(setVisibleHeight, 250); });
  document.addEventListener("fullscreenchange", function () { setTimeout(setVisibleHeight, 100); });
  if (window.visualViewport) window.visualViewport.addEventListener("resize", setVisibleHeight);
  var csrf = document.querySelector('meta[name="csrf-token"]').getAttribute("content");
  var ROLL = root.getAttribute("data-roll");
  var NAME = root.getAttribute("data-name");
  var AGENT = root.getAttribute("data-agent");
  var ATTEST_EVERY = (parseInt(root.getAttribute("data-attest-interval"), 10) || 60) * 1000;
  var QUEUE_KEY = "examdesk-pending-answers";
  var LETTERS = "ABCDEF";
  var MARK_KEY = "examdesk-pending-marks";
  // Mobile exam (camera proctored, see proctor.js): the phone's camera replaces the lab-PC check.
  var MOBILE = root.getAttribute("data-mobile") === "1";
  var proctorReady = false;

  var $ = function (id) { return document.getElementById(id); };
  var state = {
    status: "in_progress", total: 0, answered: {}, marked: {}, current: 1, deadline: 0, attestation: false,
    phase: "", startAt: 0, warnAt: 0, ack: false, finalWarning: false, canRecover: false, deviceVerified: false
  };
  var booted = false;     // first state received
  var connOk = false;
  var boundaryPending = false;
  var armed = false;      // integrity checks start once the student acknowledged the warning and entered full screen
  var finished = false;
  var question = null;
  var pending = loadQueue();
  var pendingMarks = loadMarks();
  var markFlushing = false;
  var flushing = false;
  var lastReport = {};
  var devtoolsOpen = false, smallWindow = false;

  // ------------------------------------------------------------------ full screen (standard or webkit-prefixed)
  function fsElement() { return document.fullscreenElement || document.webkitFullscreenElement || null; }
  function fsSupported() {
    var el = document.documentElement;
    return !!((document.fullscreenEnabled || document.webkitFullscreenEnabled) && (el.requestFullscreen || el.webkitRequestFullscreen));
  }
  // On a mobile exam a phone without element full screen (iPhone Safari) is allowed: leaving the
  // app is still caught by visibility and focus. Everywhere else full screen is required.
  function fsRequired() { return !MOBILE || fsSupported(); }

  // ------------------------------------------------------------------ network
  function api(method, url, body, keepalive) {
    var opts = { method: method, credentials: "same-origin", cache: "no-store", headers: { "X-CSRFToken": csrf } };
    if (keepalive) opts.keepalive = true;
    if (body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    return fetch(url, opts).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (j) { j._status = r.status; return j; });
    });
  }

  function loadQueue() {
    try { return JSON.parse(localStorage.getItem(QUEUE_KEY) || "{}") || {}; } catch (e) { return {}; }
  }
  function saveQueue() {
    try { localStorage.setItem(QUEUE_KEY, JSON.stringify(pending)); } catch (e) { /* storage full or blocked */ }
  }
  function loadMarks() {
    try { return JSON.parse(localStorage.getItem(MARK_KEY) || "{}") || {}; } catch (e) { return {}; }
  }
  function saveMarks() {
    try { localStorage.setItem(MARK_KEY, JSON.stringify(pendingMarks)); } catch (e) { /* ignore */ }
  }

  // Quiet save indicator: saved / saving / offline.
  function setSaveState(text, offline, saving) {
    var el = $("save-state");
    el.textContent = text;
    el.classList.toggle("offline", !!offline);
    el.classList.toggle("saving", !!saving);
  }

  // ------------------------------------------------------------------ state
  // The server decides the phase (waiting room, warning, live); the page only
  // counts down between polls and asks again at each boundary.
  function applyState(s) {
    if (!s || s._status === 401) { return signedOut(s && s.message); }
    if (s.state) s = s.state;
    if (s.status === undefined) return;
    connOk = true;
    booted = true;
    if (typeof s.seconds_left === "number") state.deadline = Date.now() + s.seconds_left * 1000;
    if (typeof s.starts_in === "number") state.startAt = Date.now() + s.starts_in * 1000;
    if (typeof s.warning_in === "number") state.warnAt = Date.now() + s.warning_in * 1000;
    if (s.phase) state.phase = s.phase;
    state.ack = !!s.acknowledged;
    state.finalWarning = !!s.final_warning;
    state.canRecover = !!s.can_recover;
    state.deviceVerified = !!s.device_verified;
    state.cameraReady = !!s.camera_ready;
    if (typeof s.total === "number" && s.total !== state.total) { state.total = s.total; buildNav(); }
    if (Array.isArray(s.answered) && s.status !== "submitted") {
      state.answered = {};
      s.answered.forEach(function (p) { state.answered[p] = true; });
      Object.keys(pending).forEach(function (p) { state.answered[p] = pending[p] !== null; });
    }
    if (Array.isArray(s.marked) && s.status !== "submitted") {
      state.marked = {};
      s.marked.forEach(function (p) { state.marked[p] = true; });
      Object.keys(pendingMarks).forEach(function (p) { state.marked[p] = !!pendingMarks[p]; });
    }
    paintNav();
    paintTrust(s);
    state.attestation = !!s.attestation;
    state.status = s.status;
    if (MOBILE) document.dispatchEvent(new CustomEvent("exam:state", { detail: s }));
    if (s.status === "submitted") return finish(s.submit_reason);
    if (s.status === "locked") {
      $("locked-count").textContent = state.finalWarning ? "" :
        "Violations: " + s.violations + " of " + s.violation_limit + " (the last one submits the exam)";
    }
    render();
  }

  var SCREENS = ["ov-boot", "ov-waiting", "ov-warning", "ov-ready", "ov-start"].concat(MOBILE ? ["ov-camera"] : []);
  function show(id) {
    SCREENS.forEach(function (x) { $(x).hidden = x !== id; });
  }

  function render() {
    if (finished) return;
    $("final-banner").hidden = !state.finalWarning;
    var locked = state.status === "locked";
    $("ov-locked").hidden = !locked;
    $("locked-recover").hidden = !(locked && state.canRecover);
    if (locked) { show(null); return; }
    if (!booted) { show("ov-boot"); return; }
    if (MOBILE && !proctorReady) { show("ov-camera"); $("ov-fullscreen").hidden = true; return; }
    if (!state.ack) {
      if (state.phase === "waiting") { show("ov-waiting"); updateChecks(); }
      else {
        show("ov-warning");
        document.querySelectorAll("#ov-warning [data-final]").forEach(function (e) { e.hidden = !state.finalWarning; });
        document.querySelectorAll("#ov-warning [data-normal]").forEach(function (e) { e.hidden = state.finalWarning; });
        $("ov-warning").classList.toggle("final", state.finalWarning);
      }
      $("ov-fullscreen").hidden = true;
      return;
    }
    if (!armed) { show("ov-start"); return; }
    if (state.phase !== "live") { show("ov-ready"); }
    else { show(null); if (!question) loadQuestion(state.current); }
    // Acknowledged and armed: the exam (or the ready screen) needs full screen.
    $("ov-fullscreen").hidden = !fsRequired() || !!fsElement();
  }

  // Readiness checks: a status label with text, never colour alone.
  function check(id, ok, text) {
    var span = $(id);
    span.textContent = text;
    span.className = "status " + (ok === true ? "ok" : ok === false ? "danger" : "muted");
  }
  function updateChecks() {
    check("chk-conn", connOk, connOk ? "Ready" : "Offline, retrying");
    var fsOk = fsSupported();
    if (MOBILE && !fsOk) check("chk-fs", null, "Not on this phone: allowed");
    else check("chk-fs", fsOk, fsOk ? "Ready" : "Not available: tell your invigilator");
    var extended = window.screen && window.screen.isExtended === true;
    check("chk-mon", !extended, extended ? "Second monitor connected: disconnect it" : "Ready");
    if (MOBILE && $("chk-cam")) check("chk-cam", !!state.cameraReady, state.cameraReady ? "On" : "Off: turn it on");
    $("chk-pc-row").hidden = !state.attestation;
    if (state.attestation) check("chk-pc", state.deviceVerified, state.deviceVerified ? "Verified" : "Not verified yet");
  }
  // Header: verified identity, lab PC, active session (all from the server's state).
  function paintTrust(s) {
    var pc = $("trust-pc");
    if (!pc) return;  // mobile exam: the camera status is painted by proctor.js
    var label = pc.querySelector("span");
    if (s.pc) { label.textContent = s.pc; pc.classList.remove("no"); }
    else if (s.attestation) { label.textContent = "Not verified"; pc.classList.add("no"); }
    else { label.textContent = "Not required"; pc.classList.add("no"); }
  }

  // At a phase boundary, ask the server (spread over a moment so a lab does not hit it at once).
  function boundary() {
    if (boundaryPending) return;
    boundaryPending = true;
    setTimeout(function () {
      refreshState(false).then(function () { boundaryPending = false; }, function () { boundaryPending = false; });
    }, 150 + Math.random() * 700);
  }

  function refreshState(boot) {
    return api("GET", "/exam/api/state/" + (boot ? "?boot=1" : "")).then(applyState).catch(function () {
      connOk = false;
      if (!booted) $("boot-text").textContent = "Cannot reach ExamDesk. Retrying…";
      else if (state.phase === "waiting" && !state.ack) updateChecks();
      setSaveState("Offline: retrying…", true);
    });
  }

  function signedOut(message) {
    finished = true;
    $("error-text").textContent = message || "This browser is no longer signed in to the exam (it may have been moved to another PC).";
    $("ov-error").hidden = false;
  }

  function finish(reason) {
    if (finished) return;
    finished = true;
    var dlg = $("submit-dialog");
    if (dlg.open) dlg.close();
    $("ov-locked").hidden = true;
    $("ov-fullscreen").hidden = true;
    show(null);
    $("done-reason").textContent = (reason ? reason + ". " : "") + "Your answers have been recorded. You may leave when your invigilator says so.";
    $("ov-done").hidden = false;
    try { localStorage.removeItem(QUEUE_KEY); localStorage.removeItem(MARK_KEY); } catch (e) { /* ignore */ }
    if (fsElement()) {
      var exit = document.exitFullscreen || document.webkitExitFullscreen;
      try { var p = exit.call(document); if (p && p.catch) p.catch(function () {}); } catch (e) { /* ignore */ }
    }
  }

  // ------------------------------------------------------------------ navigator
  function buildNav() {
    var nav = $("nav");
    nav.textContent = "";
    for (var i = 1; i <= state.total; i++) {
      var b = document.createElement("button");
      b.type = "button";
      b.textContent = String(i);
      b.setAttribute("data-pos", String(i));
      nav.appendChild(b);
    }
    paintNav();
  }
  function counts() {
    var answered = [], open = [], marked = [];
    for (var i = 1; i <= state.total; i++) {
      if (state.answered[i]) answered.push(i); else open.push(i);
      if (state.marked[i]) marked.push(i);
    }
    return { answered: answered, open: open, marked: marked };
  }
  function paintNav() {
    Array.prototype.forEach.call($("nav").children, function (b) {
      var p = b.getAttribute("data-pos");
      var a = !!state.answered[p], m = !!state.marked[p], cur = String(state.current) === p;
      b.classList.toggle("answered", a);
      b.classList.toggle("marked", m);
      if (cur) b.setAttribute("aria-current", "true"); else b.removeAttribute("aria-current");
      b.setAttribute("aria-label", "Question " + p + ", " + (a ? "answered" : "unanswered") + (m ? ", marked for review" : "") + (cur ? ", current" : ""));
    });
    var c = counts();
    $("count-answered").textContent = c.answered.length;
    $("count-open").textContent = c.open.length;
    $("count-marked").textContent = c.marked.length;
    $("progress-bar").style.width = (state.total ? Math.round(100 * c.answered.length / state.total) : 0) + "%";
    $("nav-toggle-text").textContent = state.total ? state.current + " / " + state.total : "Questions";
    $("nav-toggle").setAttribute("aria-label", "Question list: question " + state.current + " of " + state.total + ", " + c.answered.length + " answered");
  }
  $("nav").addEventListener("click", function (e) {
    var b = e.target.closest("button[data-pos]");
    if (b) loadQuestion(parseInt(b.getAttribute("data-pos"), 10));
  });

  // ------------------------------------------------------------------ rendering (canvas: not selectable)
  function cssVar(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); }

  function drawText(canvas, text, fontSize, weight, mark) {
    var dpr = window.devicePixelRatio || 1;
    var width = canvas.clientWidth || canvas.parentNode.clientWidth || 600;
    var ctx = canvas.getContext("2d");
    var font = (weight || "400") + " " + fontSize + "px " + cssVar("--sans");
    ctx.font = font;
    var lineHeight = Math.round(fontSize * 1.45);
    var lines = [];
    String(text).split("\n").forEach(function (para) {
      var words = para.split(/(\s+)/), line = "";
      words.forEach(function (w) {
        var test = line + w;
        if (ctx.measureText(test).width > width - 4 && line.trim()) { lines.push(line.replace(/\s+$/, "")); line = w.replace(/^\s+/, ""); }
        else line = test;
      });
      lines.push(line);
    });
    canvas.width = Math.ceil(width * dpr);
    canvas.height = Math.ceil(Math.max(lines.length, 1) * lineHeight * dpr + 6 * dpr);
    canvas.style.height = (canvas.height / dpr) + "px";
    ctx = canvas.getContext("2d");
    ctx.scale(dpr, dpr);
    ctx.font = font;
    ctx.fillStyle = cssVar("--text");
    ctx.textBaseline = "top";
    lines.forEach(function (l, i) { ctx.fillText(l, 0, i * lineHeight + 2); });
    if (!mark) return;
    // Faint per-question watermark inside the canvas itself.
    ctx.globalAlpha = 0.07;
    ctx.font = "600 12px " + cssVar("--sans");
    ctx.fillText(ROLL + " · " + NAME, Math.max(0, width - ctx.measureText(ROLL + " · " + NAME).width - 4), 2);
    ctx.globalAlpha = 1;
  }

  function renderQuestion() {
    if (!question) return;
    $("qnum").textContent = "Question " + question.position;
    $("qof").textContent = "of " + question.total;
    $("qmarks").textContent = "· " + (question.marks || 1) + " mark" + ((question.marks || 1) === 1 ? "" : "s");
    drawText($("qtext"), question.text, 19, "500", true);
    $("qtext").setAttribute("aria-label", "Question " + question.position);
    var box = $("options");
    box.textContent = "";
    question.options.forEach(function (text, i) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "option";
      b.setAttribute("role", "radio");
      b.setAttribute("aria-checked", question.selected === i ? "true" : "false");
      b.setAttribute("aria-label", "Option " + LETTERS[i]);
      b.setAttribute("data-choice", String(i));
      var letter = document.createElement("span");
      letter.className = "key";
      letter.textContent = LETTERS[i];
      var c = document.createElement("canvas");
      c.className = "qcanvas";
      b.appendChild(letter);
      b.appendChild(c);
      box.appendChild(b);
      drawText(c, text, 16, "400");
    });
    var marked = !!state.marked[question.position];
    var rb = $("review-btn");
    rb.setAttribute("aria-pressed", marked ? "true" : "false");
    rb.querySelector("span").textContent = marked ? "Marked for review" : "Mark for review";
    $("prev-btn").disabled = question.position <= 1;
    $("next-btn").disabled = question.position >= question.total;
    $("qpane").scrollTop = 0;
  }

  function loadQuestion(pos) {
    if (finished || pos < 1 || (state.total && pos > state.total)) return;
    state.current = pos;
    paintNav();
    api("GET", "/exam/api/q/" + pos + "/").then(function (res) {
      if (res._status === 401) return signedOut(res.message);
      if (res._status === 428) {
        // Mobile exam: the server has not heard from the camera lately. Never a violation:
        // ask proctor.js to report (or restart) the camera, then try again.
        question = null;
        setSaveState("Waiting for your camera…", true);
        document.dispatchEvent(new CustomEvent("exam:camera-needed"));
        setTimeout(function () { if (state.current === pos) loadQuestion(pos); }, 2500);
        return;
      }
      if (!res.ok) { question = null; return applyState(res); }
      question = res.question;
      if (Object.prototype.hasOwnProperty.call(pending, String(pos))) question.selected = pending[pos];
      if (typeof res.seconds_left === "number") state.deadline = Date.now() + res.seconds_left * 1000;
      renderQuestion();
    }).catch(function () { setSaveState("Offline: retrying…", true); setTimeout(function () { loadQuestion(pos); }, 3000); });
  }

  $("options").addEventListener("click", function (e) {
    var b = e.target.closest("button[data-choice]");
    if (!b || !question || state.status !== "in_progress") return;
    choose(parseInt(b.getAttribute("data-choice"), 10));
  });
  $("clear-btn").addEventListener("click", function () { if (question && state.status === "in_progress") choose(null); });
  $("review-btn").addEventListener("click", function () { if (question && state.status === "in_progress") toggleMark(); });

  // ------------------------------------------------------------------ mark for review (persisted server-side)
  function toggleMark() {
    var pos = question.position;
    var next = !state.marked[pos];
    state.marked[pos] = next;
    pendingMarks[pos] = next;
    saveMarks();
    renderQuestion();
    paintNav();
    flushMarks();
  }
  function flushMarks() {
    if (markFlushing || finished) return;
    var keys = Object.keys(pendingMarks);
    if (!keys.length) return;
    markFlushing = true;
    var pos = keys[0], val = pendingMarks[pos];
    api("POST", "/exam/api/mark/", { position: parseInt(pos, 10), marked: !!val }).then(function (res) {
      markFlushing = false;
      if (res._status === 401) return signedOut(res.message);
      if (res.ok || res._status === 400 || res._status === 404) {
        if (pendingMarks[pos] === val) delete pendingMarks[pos];
        saveMarks();
        return flushMarks();
      }
      applyState(res);
    }).catch(function () { markFlushing = false; setTimeout(flushMarks, 3000); });
  }

  // ------------------------------------------------------------------ keyboard: 1-6 / A-F choose, arrows move, M marks
  document.addEventListener("keydown", function (e) {
    if (e.ctrlKey || e.metaKey || e.altKey || finished || !question || state.status !== "in_progress" || !armed) return;
    if ($("submit-dialog").open) return;
    var t = e.target;
    if (t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA")) return;
    var k = (e.key || "").toLowerCase();
    var n = question.options.length;
    var idx = -1;
    if (/^[1-6]$/.test(k)) idx = parseInt(k, 10) - 1;
    else if (k.length === 1 && "abcdef".indexOf(k) >= 0) idx = "abcdef".indexOf(k);
    if (idx >= 0 && idx < n) { e.preventDefault(); choose(idx); return; }
    if (k === "arrowright" && question.position < question.total) { e.preventDefault(); loadQuestion(question.position + 1); }
    else if (k === "arrowleft" && question.position > 1) { e.preventDefault(); loadQuestion(question.position - 1); }
    else if (k === "m") { e.preventDefault(); toggleMark(); }
  });
  $("prev-btn").addEventListener("click", function () { if (question) loadQuestion(question.position - 1); });
  $("next-btn").addEventListener("click", function () { if (question) loadQuestion(question.position + 1); });

  // ------------------------------------------------------------------ autosave
  function choose(choice) {
    question.selected = choice;
    pending[question.position] = choice;
    state.answered[question.position] = choice !== null;
    saveQueue();
    renderQuestion();
    paintNav();
    flush();
  }

  function flush() {
    if (flushing || finished) return;
    var keys = Object.keys(pending);
    if (!keys.length) { setSaveState("All answers saved"); return; }
    flushing = true;
    setSaveState("Saving…", false, true);
    var pos = keys[0], choice = pending[pos];
    api("POST", "/exam/api/answer/", { position: parseInt(pos, 10), choice: choice }).then(function (res) {
      flushing = false;
      if (res._status === 401) return signedOut(res.message);
      if (res.ok || res._status === 400) {
        if (pending[pos] === choice) delete pending[pos];
        saveQueue();
        if (typeof res.seconds_left === "number") state.deadline = Date.now() + res.seconds_left * 1000;
        return flush();
      }
      // Locked or submitted: keep the queue (unlock lets it through), show the state.
      applyState(res);
      setSaveState(res.error === "locked" ? "Locked: answers not accepted" : "Not saved", true);
    }).catch(function () {
      flushing = false;
      setSaveState("Offline: " + Object.keys(pending).length + " answer(s) waiting", true);
      setTimeout(flush, 3000);
    });
  }
  window.addEventListener("online", function () { flush(); flushMarks(); });

  // ------------------------------------------------------------------ timer
  function clock(sec) {
    sec = Math.max(0, Math.round(sec));
    var h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
    return (h ? h + ":" + (m < 10 ? "0" : "") : "") + m + ":" + (s < 10 ? "0" : "") + s;
  }
  function tickTimeline() {
    var now = Date.now();
    if (!booted || state.status !== "in_progress") return;
    var toStart = (state.startAt - now) / 1000;
    if (!state.ack && state.phase === "waiting") {
      $("wait-countdown").textContent = clock(toStart);
      if (now >= state.warnAt) boundary();
    } else if (!state.ack) {
      $("warn-clock").textContent = toStart > 0
        ? "Exam starts in " + clock(toStart)
        : "Your exam time is running: " + clock((state.deadline - now) / 1000) + " left";
      if (state.phase === "warning" && toStart <= 0) boundary();
    } else if (state.phase !== "live") {
      $("ready-countdown").textContent = clock(toStart);
      if (toStart <= 0) boundary();
    }
  }

  function tick() {
    if (finished) return;
    tickTimeline();
    var left = Math.max(0, Math.round((state.deadline - Date.now()) / 1000));
    var h = Math.floor(left / 3600), m = Math.floor((left % 3600) / 60), s = left % 60;
    $("timer-value").textContent = (h ? h + ":" : "") + (m < 10 ? "0" : "") + m + ":" + (s < 10 ? "0" : "") + s;
    $("timer").classList.toggle("low", left <= 60);
    $("timer").setAttribute("aria-label", "Time left: " + (h ? h + " hours " : "") + m + " minutes");
    if (left === 0 && state.deadline) {
      // The server closes the attempt itself; ask it for the final state.
      flush();
      refreshState(false);
    }
  }

  // ------------------------------------------------------------------ integrity reports
  var violationQueue = [];
  function report(kind, detail) {
    if (!armed || finished) return;
    var now = Date.now();
    if (lastReport[kind] && now - lastReport[kind] < 1000) return;
    lastReport[kind] = now;
    violationQueue.push({ kind: kind, detail: detail || "" });
    if (MOBILE) document.dispatchEvent(new CustomEvent("exam:violation", { detail: { kind: kind } }));
    sendViolations();
  }
  function sendViolations() {
    if (!violationQueue.length) return;
    var v = violationQueue[0];
    // A phone that is leaving the app may kill a normal request: keepalive lets it finish.
    var keepalive = document.visibilityState === "hidden";
    api("POST", "/exam/api/violation/", v, keepalive).then(function (res) {
      violationQueue.shift();
      applyState(res);
      sendViolations();
    }).catch(function () { setTimeout(sendViolations, 2000); });
  }

  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "hidden") report("tab_switch", MOBILE ? "left the exam (app switch, notifications or screen off)" : "page hidden");
  });
  window.addEventListener("pagehide", function () { report("tab_switch", "page hidden (pagehide)"); });
  window.addEventListener("blur", function () { report("window_blur", "window lost focus"); });
  function onFullscreenChange() {
    if (!armed || finished) return;
    if (!fsElement()) {
      if (state.ack && state.status === "in_progress") $("ov-fullscreen").hidden = false;
      if (state.status === "in_progress") report("fullscreen_exit", "left full screen");
    } else {
      $("ov-fullscreen").hidden = true;
    }
  }
  document.addEventListener("fullscreenchange", onFullscreenChange);
  document.addEventListener("webkitfullscreenchange", onFullscreenChange);
  if (MOBILE && window.history && history.pushState) {
    // Android's back button: stay on the exam (leaving full screen is reported on its own).
    history.pushState({ exam: 1 }, "", location.href);
    window.addEventListener("popstate", function () { if (!finished) history.pushState({ exam: 1 }, "", location.href); });
  }
  ["copy", "cut", "paste"].forEach(function (type) {
    document.addEventListener(type, function (e) { e.preventDefault(); report("copy_attempt", type); });
  });
  ["contextmenu", "selectstart", "dragstart", "drop"].forEach(function (type) {
    document.addEventListener(type, function (e) { e.preventDefault(); });
  });
  window.addEventListener("beforeprint", function () { report("print_attempt", "print dialog"); });

  document.addEventListener("keydown", function (e) {
    var k = (e.key || "").toLowerCase();
    var mod = e.ctrlKey || e.metaKey;
    var kind = null;
    if (mod && ["c", "x", "v", "a", "insert"].indexOf(k) >= 0) kind = "copy_attempt";
    else if (e.shiftKey && (k === "insert" || k === "delete")) kind = "copy_attempt";
    else if (mod && (k === "p" || k === "s")) kind = "print_attempt";
    else if (k === "f12" || (mod && e.shiftKey && ["i", "j", "c", "k"].indexOf(k) >= 0) || (mod && k === "u")) kind = "devtools";
    else if (k === "f5" || (mod && (k === "r" || k === "+" || k === "-" || k === "=" || k === "0"))) kind = "blocked";
    if (kind) {
      e.preventDefault();
      e.stopPropagation();
      if (kind !== "blocked") report(kind, "shortcut " + (mod ? "Ctrl+" : "") + (e.shiftKey ? "Shift+" : "") + e.key);
    }
  }, true);
  document.addEventListener("keyup", function (e) {
    if (e.key === "PrintScreen") report("print_attempt", "PrintScreen key");
  });
  window.addEventListener("beforeunload", function (e) {
    if (armed && !finished) { e.preventDefault(); e.returnValue = ""; }
  });

  function checkWindow() {
    // Phones: the viewport changes with the address bar and keyboard, so size-based
    // devtools and small-window heuristics would only produce false alarms.
    if (!armed || finished || MOBILE) return;
    // Docked developer tools shrink the viewport while the outer window stays full size.
    var gapW = window.outerWidth - window.innerWidth, gapH = window.outerHeight - window.innerHeight;
    var open = document.fullscreenElement ? (gapW > 100 || gapH > 100) : (gapW > 200 || gapH > 250);
    if (open && !devtoolsOpen) report("devtools", "viewport gap " + gapW + "x" + gapH);
    devtoolsOpen = open;
    // Outer size is the real window (unaffected by page zoom or docked tools).
    var small = window.outerWidth < screen.availWidth * 0.75 || window.outerHeight < screen.availHeight * 0.6;
    if (small && !smallWindow) report("window_resized", window.outerWidth + "x" + window.outerHeight);
    smallWindow = small;
  }
  window.addEventListener("resize", checkWindow);

  function checkMonitors() {
    if (window.screen && window.screen.isExtended === true) report("multiple_monitors", "screen.isExtended");
  }
  if (window.screen && window.screen.addEventListener) {
    try { window.screen.addEventListener("change", checkMonitors); } catch (e) { /* older browsers */ }
  }

  // ------------------------------------------------------------------ watermark
  function paintWatermark() {
    var c = document.createElement("canvas");
    c.width = 360; c.height = 200;
    var ctx = c.getContext("2d");
    ctx.translate(180, 100);
    ctx.rotate(-Math.PI / 7);
    ctx.textAlign = "center";
    ctx.fillStyle = cssVar("--text");
    ctx.globalAlpha = 0.06;
    ctx.font = "600 17px " + cssVar("--sans");
    ctx.fillText(ROLL + " · " + NAME, 0, 0);
    ctx.font = "400 12px " + cssVar("--sans");
    ctx.fillText(new Date().toLocaleDateString("en-IN"), 0, 20);
    $("watermark").style.backgroundImage = "url(" + c.toDataURL("image/png") + ")";
  }

  // ------------------------------------------------------------------ AxonDesk attestation
  function attestOnce() {
    return api("POST", "/exam/api/attest/nonce/", {}).then(function (res) {
      if (!res.ok) return null;
      var ctrl = window.AbortController ? new AbortController() : null;
      var timer = setTimeout(function () { if (ctrl) ctrl.abort(); }, 6000);
      return fetch(AGENT + "/attest?nonce=" + encodeURIComponent(res.nonce) + "&aud=examdesk", {
        mode: "cors", cache: "no-store", credentials: "omit", signal: ctrl ? ctrl.signal : undefined
      }).then(function (r) { if (!r.ok) throw new Error("agent " + r.status); return r.json(); })
        .then(function (j) { return { token: j.token }; })
        .catch(function (e) { return { error: String(e && e.message || e).slice(0, 80) }; })
        .finally(function () { clearTimeout(timer); })
        .then(function (proof) { return api("POST", "/exam/api/attest/", proof); });
    });
  }
  function attestLoop() {
    if (finished) return;
    if (!state.attestation) { setTimeout(attestLoop, ATTEST_EVERY); return; }
    attestOnce().then(function (res) {
      if (res) applyState(res);
      // One retry after a failure; a second failure is a violation (decided by the server).
      setTimeout(attestLoop, res && res.retry ? 5000 : ATTEST_EVERY);
    }).catch(function () { setTimeout(attestLoop, ATTEST_EVERY); });
  }

  // ------------------------------------------------------------------ submit (confirmation with counts)
  function jumpButtons(box, list) {
    box.textContent = "";
    list.forEach(function (p) {
      var b = document.createElement("button");
      b.type = "button";
      b.textContent = String(p);
      b.setAttribute("aria-label", "Go to question " + p);
      b.addEventListener("click", function () { $("submit-dialog").close(); loadQuestion(p); });
      box.appendChild(b);
    });
  }
  $("submit-btn").addEventListener("click", function () {
    if (state.status !== "in_progress" || !state.ack || state.phase !== "live") return;
    var c = counts();
    $("sum-answered").textContent = c.answered.length;
    $("sum-open").textContent = c.open.length;
    $("sum-marked").textContent = c.marked.length;
    $("sum-open-row").hidden = !c.open.length;
    $("sum-marked-row").hidden = !c.marked.length;
    jumpButtons($("sum-open-list"), c.open);
    jumpButtons($("sum-marked-list"), c.marked);
    $("sum-time").textContent = $("timer-value").textContent;
    var dlg = $("submit-dialog");
    dlg.showModal();
    $("submit-cancel").focus();
  });
  $("submit-cancel").addEventListener("click", function () { $("submit-dialog").close(); });
  $("submit-dialog").addEventListener("cancel", function (e) { if ($("submit-confirm").disabled) e.preventDefault(); });
  $("submit-confirm").addEventListener("click", function () {
    var yes = $("submit-confirm"), no = $("submit-cancel");
    if (yes.disabled) return;
    yes.disabled = true; no.disabled = true;
    yes.classList.add("is-loading"); yes.setAttribute("aria-busy", "true");
    var reset = function () { yes.disabled = false; no.disabled = false; yes.classList.remove("is-loading"); yes.removeAttribute("aria-busy"); };
    var waitFlush = function (n) {
      if ((Object.keys(pending).length || Object.keys(pendingMarks).length) && n > 0) { flush(); flushMarks(); return setTimeout(function () { waitFlush(n - 1); }, 500); }
      api("POST", "/exam/api/submit/", {}).then(function (res) { reset(); $("submit-dialog").close(); applyState(res); })
        .catch(function () { reset(); setSaveState("Offline: submit not sent", true); });
    };
    waitFlush(20);
  });

  // ------------------------------------------------------------------ start
  function enterFullscreen() {
    var el = document.documentElement;
    if (!fsSupported()) {
      // iPhone Safari has no element full screen: a mobile exam continues without it.
      return MOBILE ? Promise.resolve() : Promise.reject(new Error("no fullscreen"));
    }
    var request = el.requestFullscreen ? function () { return el.requestFullscreen({ navigationUI: "hide" }); }
      : function () { var r = el.webkitRequestFullscreen(); return r && r.then ? r : new Promise(function (ok) { setTimeout(ok, 300); }); };
    // Some embedded browsers never settle the promise; give up after 4 s.
    return Promise.race([
      request(),
      new Promise(function (_, reject) { setTimeout(function () { reject(new Error("timeout")); }, 4000); })
    ]).then(function () {
      if (!fsElement()) throw new Error("not in full screen");
      // Phones: keep it upright where the browser allows a lock (Android, in full screen).
      if (MOBILE && window.screen && screen.orientation && screen.orientation.lock) {
        screen.orientation.lock("portrait-primary").catch(function () { /* not supported: rotation is still detected */ });
      }
    });
  }
  function arm() {
    armed = true;
    checkMonitors();
    checkWindow();
    flush();
    flushMarks();
    render();
  }
  var SECOND_MONITOR = "A second monitor is connected. Disconnect it (or ask your invigilator), then try again.";
  var NO_FULLSCREEN = MOBILE ? "This browser refused full screen. Use Chrome on Android or Safari on iPhone, or ask your invigilator."
    : "This browser refused full screen. Use the lab browser, or ask your invigilator.";

  // Mandatory warning: tick the box, enter full screen, the server records the acknowledgement.
  $("ack-box").addEventListener("change", function () { $("ack-btn").disabled = !$("ack-box").checked; });
  $("ack-btn").addEventListener("click", function () {
    var btn = $("ack-btn");
    if (!$("ack-box").checked || btn.disabled) return;
    if (window.screen && window.screen.isExtended === true) { $("ack-msg").textContent = SECOND_MONITOR; return; }
    $("ack-msg").textContent = "";
    btn.disabled = true;
    enterFullscreen().then(function () {
      return api("POST", "/exam/api/ack/", { understood: true }).catch(function () { throw new Error("offline"); }).then(function (res) {
        btn.disabled = false;
        if (res._status === 401) return signedOut(res.message);
        if (res.error === "camera_required") document.dispatchEvent(new CustomEvent("exam:camera-needed"));
        if (!res.ok) { $("ack-msg").textContent = res.message || "Not recorded. Try again."; return applyState(res); }
        $("ack-box").checked = false;
        btn.disabled = true;
        applyState(res);
        arm();
      });
    }).catch(function (e) {
      btn.disabled = false;
      $("ack-msg").textContent = e && e.message === "offline" ? "Offline: try again." : NO_FULLSCREEN;
    });
  });

  // Reloaded after acknowledging: back into full screen (a reload is itself recorded by the server).
  $("start-btn").addEventListener("click", function () {
    if (window.screen && window.screen.isExtended === true) {
      // Refuse to start rather than count it: the student can unplug the second screen first.
      $("start-msg").textContent = SECOND_MONITOR;
      return;
    }
    enterFullscreen().then(arm).catch(function () { $("start-msg").textContent = NO_FULLSCREEN; });
  });

  // Recovery code from the invigilator, on the lock screen.
  $("locked-recover").addEventListener("submit", function (e) {
    e.preventDefault();
    var input = $("recover-code"), btn = $("locked-recover").querySelector("button");
    var code = input.value.replace(/[^A-Za-z0-9]/g, "").toUpperCase();
    if (!code) { $("recover-msg").textContent = "Enter the code your invigilator gave you."; return; }
    btn.disabled = true;
    api("POST", "/exam/api/recover/", { code: code }).then(function (res) {
      btn.disabled = false;
      if (!res.ok) { $("recover-msg").textContent = res.message || "That code did not work."; return; }
      input.value = "";
      $("recover-msg").textContent = "";
      question = null;
      applyState(res.state);
    }).catch(function () { btn.disabled = false; $("recover-msg").textContent = "Offline: try again."; });
  });
  $("refs-btn").addEventListener("click", function () {
    enterFullscreen().then(function () { $("ov-fullscreen").hidden = true; }).catch(function () {});
  });

  // ------------------------------------------------------------------ mobile exam: camera (proctor.js)
  if (MOBILE) {
    document.addEventListener("proctor:state", function (e) { if (!finished) applyState(e.detail); });
    document.addEventListener("proctor:ready", function () { proctorReady = true; render(); });
  }

  // ------------------------------------------------------------------ question list as a bottom sheet (phones)
  function setNavOpen(open) {
    var nav = $("navigator");
    nav.classList.toggle("open", open);
    $("nav-backdrop").hidden = !open;
    $("nav-toggle").setAttribute("aria-expanded", open ? "true" : "false");
    if (open) { var cur = nav.querySelector('[aria-current="true"]') || nav.querySelector("button[data-pos]"); if (cur) cur.focus(); }
  }
  $("nav-toggle").addEventListener("click", function () { setNavOpen(!$("navigator").classList.contains("open")); });
  $("nav-close").addEventListener("click", function () { setNavOpen(false); $("nav-toggle").focus(); });
  $("nav-backdrop").addEventListener("click", function () { setNavOpen(false); });
  $("nav").addEventListener("click", function (e) { if (e.target.closest("button[data-pos]")) setNavOpen(false); });
  document.addEventListener("keydown", function (e) { if (e.key === "Escape" && $("navigator").classList.contains("open")) setNavOpen(false); });

  if (MOBILE && !fsSupported()) {
    // iPhone Safari: no full screen to enter.
    $("ack-btn").textContent = "Continue";
    $("start-btn").textContent = "Continue";
  }
  paintWatermark();
  render();
  refreshState(true).then(function () {
    var firstOpen = 1;
    for (var i = 1; i <= state.total; i++) { if (!state.answered[i]) { firstOpen = i; break; } }
    state.current = firstOpen;
    paintNav();
  });
  setInterval(tick, 1000);
  setInterval(checkWindow, 1000);
  (function poll() {
    if (finished) return;
    var every = state.status === "locked" ? 4000 : (state.phase !== "live" || !state.ack ? 10000 : 15000);
    setTimeout(function () { refreshState(false).then(poll, poll); }, every);
  })();
  setTimeout(attestLoop, ATTEST_EVERY);
  window.addEventListener("resize", function () { if (question) renderQuestion(); });
  // Canvas text needs the bundled font: redraw once Inter Tight has loaded.
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(function () { if (question) renderQuestion(); paintWatermark(); });
})();
