// Recovery code entry on the locked / submitted pages. The server checks the code
// (one-time, per attempt, rate-limited) and decides what happens next.
(function () {
  "use strict";
  var form = document.querySelector("form[data-recover]");
  if (!form) return;
  var input = form.querySelector("input[name=code]");
  var btn = form.querySelector("button[type=submit]");
  var msg = form.querySelector("[data-recover-msg]");
  function show(text, kind) {
    msg.textContent = text || "";
    msg.className = "notice " + (kind || "error");
    msg.hidden = !text;
  }
  input.addEventListener("input", function () {
    var clean = input.value.toUpperCase().replace(/[^A-Z0-9]/g, "").slice(0, 12);
    if (clean !== input.value) input.value = clean;
  });
  form.addEventListener("submit", function (e) {
    e.preventDefault();
    if (!input.value) { show("Enter the code your invigilator gave you."); input.focus(); return; }
    window.ExamDesk.busy(btn, true);
    fetch(form.getAttribute("data-recover"), {
      method: "POST", credentials: "same-origin", cache: "no-store",
      headers: { "Content-Type": "application/json", "X-CSRFToken": window.ExamDesk.csrf() },
      body: JSON.stringify({ code: input.value })
    }).then(function (r) { return r.json(); }).then(function (res) {
      window.ExamDesk.busy(btn, false);
      if (res.ok && res.next) { show("Code accepted. Opening your exam…", "success"); window.location.assign(res.next); return; }
      if (res.ok) { show(res.message, "success"); input.value = ""; btn.disabled = true; return; }
      show(res.message || "That code did not work.");
    }).catch(function () { window.ExamDesk.busy(btn, false); show("Could not reach ExamDesk. Try again."); });
  });
})();
