// Student sign-in: roll no + exam code (+ student id), then AxonDesk lab-PC attestation when required.
(function () {
  "use strict";
  var form = document.getElementById("signin");
  if (!form) return;
  var msg = document.getElementById("signin-msg");
  var btn = document.getElementById("signin-btn");
  var csrf = document.querySelector('meta[name="csrf-token"]').getAttribute("content");

  function show(text, kind) {
    msg.textContent = text;
    msg.className = "notice " + (kind || "");
    msg.hidden = !text;
  }

  function postJSON(url, data) {
    return fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRFToken": csrf },
      body: JSON.stringify(data)
    }).then(function (r) {
      return r.json().catch(function () { return { ok: false, message: "Server error (" + r.status + ")." }; });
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

  form.addEventListener("submit", function (e) {
    e.preventDefault();
    btn.disabled = true;
    show("Signing in…");
    var data = {
      code: form.code.value.replace(/\s+/g, "").toUpperCase(),
      roll_no: form.roll_no.value.trim(),
      student_id: form.student_id.value.trim()
    };
    postJSON(form.getAttribute("data-api"), data)
      .then(function (res) {
        if (res.ok && res.attest) {
          show("Checking this lab PC with AxonDesk…");
          return attest(res.agent || form.getAttribute("data-agent"), res.nonce).then(function (proof) {
            return postJSON(form.getAttribute("data-attest-api"), proof);
          });
        }
        return res;
      })
      .then(function (res) {
        if (res.ok && res.next) {
          show("Signed in. Opening your exam…", "success");
          window.location.assign(res.next);
          return;
        }
        show(res.message || "Sign-in failed.", "error");
        btn.disabled = false;
      })
      .catch(function () {
        show("Could not reach ExamDesk. Check the network and try again.", "error");
        btn.disabled = false;
      });
  });
})();
