/* UploadDesk staff pages: live progress of the background copy check. */
(function () {
  "use strict";
  var box = document.querySelector("[data-check-progress]");
  if (!box) return;
  var url = box.getAttribute("data-check-progress");
  var bar = box.querySelector("progress");
  var text = box.querySelector("[data-progress-text]");
  var meta = box.querySelector("[data-progress-meta]");
  var wasBusy = box.getAttribute("data-busy") === "1";
  var timer = null;

  function render(d) {
    box.setAttribute("data-busy", d.busy ? "1" : "0");
    if (d.busy) {
      bar.hidden = false;
      if (d.running && d.total) { bar.max = d.total; bar.value = d.done; } else { bar.removeAttribute("value"); }
      text.textContent = d.running
        ? "Checking: " + d.percent + "% (" + d.done + " of " + d.total + " steps)" + (d.queued ? "; " + d.queued + " more queued" : "")
        : "Waiting for the checker (" + d.queued + " queued)";
    } else {
      bar.hidden = true;
      text.textContent = d.checked + " of " + d.submissions + " submissions checked · " + d.flagged + " flagged pair" + (d.flagged === 1 ? "" : "s");
    }
    if (meta) meta.textContent = d.last ? ("Last check " + d.last.finished + ": " + (d.last.status === "failed" ? "failed. " : "") + d.last.message) : "";
  }

  function poll() {
    fetch(url, { headers: { Accept: "application/json" }, credentials: "same-origin" })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (!d) return;
        render(d);
        if (wasBusy && !d.busy) {
          var reload = box.getAttribute("data-reload-when-done");
          if (reload) { window.location.reload(); return; }
        }
        wasBusy = d.busy;
        timer = window.setTimeout(poll, d.busy ? 2000 : 10000);
      })
      .catch(function () { timer = window.setTimeout(poll, 10000); });
  }
  poll();
  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "visible" && timer) { window.clearTimeout(timer); poll(); }
  });
})();
