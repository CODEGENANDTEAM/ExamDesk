// Student sign-in: roll no + exam code (+ student id), then AxonDesk lab-PC attestation when required.
// The server answers with one generic error for any wrong credentials; only once the
// credentials are proven does it say "not open yet", "closed", "already submitted", etc.
(function () {
  "use strict";
  var form = document.getElementById("signin");
  if (!form) return;
  var msg = document.getElementById("signin-msg");
  var btn = document.getElementById("signin-btn");
  var csrf = document.querySelector('meta[name="csrf-token"]').getAttribute("content");
  var BTN_TEXT = btn.textContent;
  var retryTimer = null, countdownTimer = null;

  function show(text, kind) {
    msg.textContent = text || "";
    msg.className = "notice " + (kind || "info");
    msg.setAttribute("role", kind === "error" ? "alert" : "status");
    msg.hidden = !text;
  }

  function busy(on, label) {
    btn.disabled = !!on;
    btn.classList.toggle("is-loading", !!on);
    if (on) btn.setAttribute("aria-busy", "true"); else btn.removeAttribute("aria-busy");
    btn.textContent = on && label ? label : BTN_TEXT;
  }

  function fieldError(input, text) {
    var err = document.getElementById(input.id + "-error");
    if (text) input.setAttribute("aria-invalid", "true"); else input.removeAttribute("aria-invalid");
    if (err) { err.textContent = text || ""; err.hidden = !text; }
  }

  // Exam code: upper case, letters and digits only, at most 6.
  form.code.addEventListener("input", function () {
    var el = form.code, before = el.value;
    var clean = before.toUpperCase().replace(/[^A-Z0-9]/g, "").slice(0, 6);
    if (clean !== before) {
      var pos = Math.min(clean.length, el.selectionStart || clean.length);
      el.value = clean;
      try { el.setSelectionRange(pos, pos); } catch (e) { /* not supported */ }
    }
    if (clean.length === 6) fieldError(el, "");
  });
  form.roll_no.addEventListener("input", function () { if (form.roll_no.value.trim()) fieldError(form.roll_no, ""); });

  function validate() {
    var first = null;
    if (form.code.value.replace(/\s+/g, "").length !== 6) {
      fieldError(form.code, "Enter the 6-character exam code from the projector.");
      first = form.code;
    } else fieldError(form.code, "");
    if (!form.roll_no.value.trim()) {
      fieldError(form.roll_no, "Enter your roll number.");
      first = first || form.roll_no;
    } else fieldError(form.roll_no, "");
    if (first) first.focus();
    return !first;
  }

  function postJSON(url, data) {
    return fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRFToken": csrf },
      body: JSON.stringify(data)
    }).then(function (r) {
      return r.json().catch(function () { return { ok: false, message: "Server error (" + r.status + "). Try again." }; });
    });
  }

  function attest(agent, nonce) {
    var ctrl = window.AbortController ? new AbortController() : null;
    var timer = setTimeout(function () { if (ctrl) ctrl.abort(); }, 6000);
    var url = agent + "/attest?nonce=" + encodeURIComponent(nonce) + "&aud=examdesk";
    return fetch(url, { mode: "cors", cache: "no-store", credentials: "omit", signal: ctrl ? ctrl.signal : undefined })
      .then(function (r) {
        if (!r.ok) throw new Error("agent HTTP " + r.status);
        return r.json();
      })
      .then(function (j) {
        if (!j || typeof j.token !== "string") throw new Error("agent sent no token");
        return { token: j.token };
      })
      .catch(function (e) { return { error: String(e && e.message || e).slice(0, 100) }; })
      .finally(function () { clearTimeout(timer); });
  }

  function clearRetry() {
    clearTimeout(retryTimer); clearInterval(countdownTimer);
    retryTimer = countdownTimer = null;
  }

  function fmt(sec) {
    var h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
    return (h ? h + " h " : "") + m + " min " + (s < 10 ? "0" : "") + s + " s";
  }

  // Not open yet: count down, then try again by itself shortly after it opens
  // (spread over a few seconds so a full lab does not hit the server at once).
  function scheduleRetry(res) {
    clearRetry();
    var left = Math.max(0, res.opens_in | 0);
    if (left > 3 * 3600) { show(res.message + " Come back then and sign in again.", "info"); return; }
    var target = Date.now() + (left + 2 + Math.random() * 6) * 1000;
    var paint = function () {
      var sec = Math.max(0, Math.round((target - Date.now()) / 1000));
      show(res.message + " Starts in " + fmt(sec) + ". Keep this page open: you will be signed in automatically.", "info");
    };
    paint();
    countdownTimer = setInterval(paint, 1000);
    retryTimer = setTimeout(function () { clearRetry(); submit(); }, target - Date.now());
  }

  function handle(res) {
    if (res.ok && res.next) {
      var text = res.state === "submitted" ? "You have already submitted this exam. Opening your summary…"
        : res.state === "locked" ? "Your exam is locked. Opening…"
        : "Signed in. Opening your exam…";
      show(text, res.state ? "info" : "success");
      window.location.assign(res.next);
      return;
    }
    busy(false);
    if (res.error === "not_open") { scheduleRetry(res); return; }
    var kind = (res.error === "ended" || res.error === "elsewhere") ? "warning" : "error";
    show(res.message || "Sign-in failed. Try again.", kind);
  }

  function submit() {
    clearRetry();
    if (!validate()) { show(""); return; }
    busy(true, "Signing in…");
    show("");
    var data = {
      code: form.code.value.replace(/\s+/g, "").toUpperCase(),
      roll_no: form.roll_no.value.trim(),
      student_id: form.student_id.value.trim()
    };
    postJSON(form.getAttribute("data-api"), data)
      .then(function (res) {
        if (res.ok && res.attest) {
          busy(true, "Checking this lab PC…");
          show("Checking this lab PC with AxonDesk…", "info");
          return attest(res.agent || form.getAttribute("data-agent"), res.nonce).then(function (proof) {
            return postJSON(form.getAttribute("data-attest-api"), proof);
          });
        }
        return res;
      })
      .then(handle)
      .catch(function () {
        busy(false);
        show("Could not reach ExamDesk. Check the network and try again.", "error");
      });
  }

  form.addEventListener("submit", function (e) {
    e.preventDefault();
    if (btn.disabled) return;
    submit();
  });
})();
