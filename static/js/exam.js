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
  var csrf = document.querySelector('meta[name="csrf-token"]').getAttribute("content");
  var ROLL = root.getAttribute("data-roll");
  var NAME = root.getAttribute("data-name");
  var AGENT = root.getAttribute("data-agent");
  var ATTEST_EVERY = (parseInt(root.getAttribute("data-attest-interval"), 10) || 60) * 1000;
  var QUEUE_KEY = "examdesk-pending-answers";
  var LETTERS = "ABCDEF";

  var $ = function (id) { return document.getElementById(id); };
  var state = { status: "in_progress", total: 0, answered: {}, current: 1, deadline: 0, attestation: false };
  var armed = false;      // integrity checks start once the student entered full screen
  var finished = false;
  var question = null;
  var pending = loadQueue();
  var flushing = false;
  var lastReport = {};
  var devtoolsOpen = false, smallWindow = false;

  // ------------------------------------------------------------------ network
  function api(method, url, body) {
    var opts = { method: method, credentials: "same-origin", cache: "no-store", headers: { "X-CSRFToken": csrf } };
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

  function setSaveState(text, offline) {
    var el = $("save-state");
    el.textContent = text;
    el.classList.toggle("offline", !!offline);
  }

  // ------------------------------------------------------------------ state
  function applyState(s) {
    if (!s || s._status === 401) { return signedOut(s && s.message); }
    if (s.state) s = s.state;
    if (s.status === undefined) return;
    if (typeof s.seconds_left === "number") state.deadline = Date.now() + s.seconds_left * 1000;
    if (typeof s.total === "number" && s.total !== state.total) { state.total = s.total; buildNav(); }
    if (Array.isArray(s.answered) && s.status !== "submitted") {
      state.answered = {};
      s.answered.forEach(function (p) { state.answered[p] = true; });
      Object.keys(pending).forEach(function (p) { state.answered[p] = pending[p] !== null; });
      paintNav();
    }
    state.attestation = !!s.attestation;
    var was = state.status;
    state.status = s.status;
    if (s.status === "submitted") return finish(s.submit_reason);
    var locked = s.status === "locked";
    $("ov-locked").hidden = !locked;
    if (locked) {
      $("locked-count").textContent = "Violations: " + s.violations + " of " + s.violation_limit + " (the last one submits the exam)";
    }
    if (was === "locked" && !locked && armed) {
      // Unlocked by the invigilator: the student must be back in full screen first.
      if (!document.fullscreenElement) $("ov-fullscreen").hidden = false;
      if (!question) loadQuestion(state.current);
    }
  }

  function refreshState(boot) {
    return api("GET", "/exam/api/state/" + (boot ? "?boot=1" : "")).then(applyState).catch(function () {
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
    $("ov-locked").hidden = true;
    $("ov-fullscreen").hidden = true;
    $("ov-start").hidden = true;
    $("done-reason").textContent = (reason ? reason + ". " : "") + "Your answers have been recorded. You may leave when your invigilator says so.";
    $("ov-done").hidden = false;
    try { localStorage.removeItem(QUEUE_KEY); } catch (e) { /* ignore */ }
    if (document.fullscreenElement && document.exitFullscreen) document.exitFullscreen().catch(function () {});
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
  function paintNav() {
    var count = 0;
    Array.prototype.forEach.call($("nav").children, function (b) {
      var p = b.getAttribute("data-pos");
      b.classList.toggle("answered", !!state.answered[p]);
      b.classList.toggle("current", String(state.current) === p);
      if (state.answered[p]) count++;
    });
    $("answered-count").textContent = count + " of " + state.total + " answered";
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
    $("qnum").textContent = "Question " + question.position + " of " + question.total;
    drawText($("qtext"), question.text, 19, "500", true);
    var box = $("options");
    box.textContent = "";
    question.options.forEach(function (text, i) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "option" + (question.selected === i ? " selected" : "");
      b.setAttribute("data-choice", String(i));
      var letter = document.createElement("span");
      letter.className = "letter";
      letter.textContent = LETTERS[i];
      var c = document.createElement("canvas");
      c.className = "qcanvas";
      b.appendChild(letter);
      b.appendChild(c);
      box.appendChild(b);
      drawText(c, text, 16, "400");
    });
    $("prev-btn").disabled = question.position <= 1;
    $("next-btn").disabled = question.position >= question.total;
  }

  function loadQuestion(pos) {
    if (finished || pos < 1 || (state.total && pos > state.total)) return;
    state.current = pos;
    paintNav();
    api("GET", "/exam/api/q/" + pos + "/").then(function (res) {
      if (res._status === 401) return signedOut(res.message);
      if (!res.ok) return applyState(res);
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
    setSaveState("Saving…");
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
  window.addEventListener("online", flush);

  // ------------------------------------------------------------------ timer
  function tick() {
    if (finished) return;
    var left = Math.max(0, Math.round((state.deadline - Date.now()) / 1000));
    var m = Math.floor(left / 60), s = left % 60;
    var t = $("timer");
    t.textContent = (m < 10 ? "0" : "") + m + ":" + (s < 10 ? "0" : "") + s;
    t.classList.toggle("low", left <= 60);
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
    sendViolations();
  }
  function sendViolations() {
    if (!violationQueue.length) return;
    var v = violationQueue[0];
    api("POST", "/exam/api/violation/", v).then(function (res) {
      violationQueue.shift();
      applyState(res);
      sendViolations();
    }).catch(function () { setTimeout(sendViolations, 2000); });
  }

  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "hidden") report("tab_switch", "page hidden");
  });
  window.addEventListener("blur", function () { report("window_blur", "window lost focus"); });
  document.addEventListener("fullscreenchange", function () {
    if (!armed || finished) return;
    if (!document.fullscreenElement) {
      $("ov-fullscreen").hidden = false;
      if (state.status === "in_progress") report("fullscreen_exit", "left full screen");
    } else {
      $("ov-fullscreen").hidden = true;
    }
  });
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
    if (!armed || finished) return;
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

  // ------------------------------------------------------------------ submit
  $("submit-btn").addEventListener("click", function () {
    if (state.status !== "in_progress") return;
    var answered = Object.keys(state.answered).filter(function (k) { return state.answered[k]; }).length;
    var ov = document.createElement("div");
    ov.className = "overlay";
    ov.setAttribute("role", "dialog");
    ov.setAttribute("aria-modal", "true");
    ov.setAttribute("aria-labelledby", "confirm-title");
    var h = document.createElement("h1"); h.id = "confirm-title"; h.textContent = "Submit your exam?";
    var p = document.createElement("p"); p.textContent = "You answered " + answered + " of " + state.total + " questions. After submitting you cannot change any answer.";
    var row = document.createElement("div"); row.className = "row center";
    var yes = document.createElement("button"); yes.type = "button"; yes.className = "btn primary big"; yes.textContent = "Yes, submit";
    var no = document.createElement("button"); no.type = "button"; no.className = "btn big"; no.textContent = "Go back";
    row.appendChild(no); row.appendChild(yes);
    ov.appendChild(h); ov.appendChild(p); ov.appendChild(row);
    document.body.appendChild(ov);
    no.focus();
    no.addEventListener("click", function () { ov.remove(); });
    yes.addEventListener("click", function () {
      if (yes.disabled) return;
      yes.disabled = true; no.disabled = true;
      yes.classList.add("is-loading"); yes.setAttribute("aria-busy", "true");
      var waitFlush = function (n) {
        if (Object.keys(pending).length && n > 0) { flush(); return setTimeout(function () { waitFlush(n - 1); }, 500); }
        api("POST", "/exam/api/submit/", {}).then(function (res) { ov.remove(); applyState(res); })
          .catch(function () {
            yes.disabled = false; no.disabled = false; yes.classList.remove("is-loading"); yes.removeAttribute("aria-busy");
            setSaveState("Offline: submit not sent", true);
          });
      };
      waitFlush(20);
    });
  });

  // ------------------------------------------------------------------ start
  function enterFullscreen() {
    var el = document.documentElement;
    if (!el.requestFullscreen) return Promise.reject(new Error("no fullscreen"));
    // Some embedded browsers never settle the promise; give up after 4 s.
    return Promise.race([
      el.requestFullscreen({ navigationUI: "hide" }),
      new Promise(function (_, reject) { setTimeout(function () { reject(new Error("timeout")); }, 4000); })
    ]).then(function () {
      if (!document.fullscreenElement) throw new Error("not in full screen");
    });
  }
  $("start-btn").addEventListener("click", function () {
    if (window.screen && window.screen.isExtended === true) {
      // Refuse to start rather than count it: the student can unplug the second screen first.
      $("start-msg").textContent = "A second monitor is connected. Disconnect it (or ask your invigilator), then try again.";
      return;
    }
    enterFullscreen().then(function () {
      $("ov-start").hidden = true;
      armed = true;
      checkMonitors();
      checkWindow();
      loadQuestion(state.current);
      flush();
    }).catch(function () {
      $("start-msg").textContent = "This browser refused full screen. Use the lab browser, or ask your invigilator.";
    });
  });
  $("refs-btn").addEventListener("click", function () {
    enterFullscreen().then(function () { $("ov-fullscreen").hidden = true; }).catch(function () {});
  });

  paintWatermark();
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
    setTimeout(function () { refreshState(false).then(poll, poll); }, state.status === "locked" ? 4000 : 15000);
  })();
  setTimeout(attestLoop, ATTEST_EVERY);
  window.addEventListener("resize", function () { if (question) renderQuestion(); });
})();
