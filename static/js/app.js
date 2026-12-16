// Small helpers shared by staff pages. No framework, no inline handlers (strict CSP).
(function () {
  "use strict";

  function csrfToken() {
    var meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.getAttribute("content") : "";
  }

  window.ExamDesk = {
    csrf: csrfToken,
    postForm: function (url, data) {
      var body = new URLSearchParams();
      Object.keys(data || {}).forEach(function (k) { body.append(k, data[k]); });
      return fetch(url, {
        method: "POST",
        credentials: "same-origin",
        headers: { "X-CSRFToken": csrfToken(), "Content-Type": "application/x-www-form-urlencoded" },
        body: body.toString()
      }).then(function (r) { return r.json().then(function (j) { j._status = r.status; return j; }); });
    },
    // Busy state for a submit button: spinner, disabled, aria-busy.
    busy: function (btn, on) {
      if (!btn) return;
      btn.disabled = !!on;
      btn.classList.toggle("is-loading", !!on);
      if (on) btn.setAttribute("aria-busy", "true"); else btn.removeAttribute("aria-busy");
    }
  };

  document.addEventListener("click", function (e) {
    var toggle = e.target.closest("[data-theme-toggle]");
    if (toggle) {
      var next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      try { localStorage.setItem("examdesk-theme", next); } catch (err) { /* ignore */ }
    }
  });

  // <form data-confirm="..."> asks before submitting. Every real (non-JS) POST
  // then locks its buttons so a double click cannot post twice.
  document.addEventListener("submit", function (e) {
    var form = e.target;
    if (e.defaultPrevented || !form.getAttribute) return;
    var msg = form.getAttribute("data-confirm");
    if (msg && !window.confirm(msg)) { e.preventDefault(); return; }
    if (form.getAttribute("data-busy") === "1") { e.preventDefault(); return; }
    if ((form.getAttribute("method") || "get").toLowerCase() !== "post") return;
    form.setAttribute("data-busy", "1");
    var clicked = e.submitter || form.querySelector("button[type=submit], button:not([type])");
    // Deferred so the clicked button's name/value still goes with the form.
    setTimeout(function () {
      form.querySelectorAll("button[type=submit], button:not([type])").forEach(function (b) { b.disabled = true; });
      window.ExamDesk.busy(clicked, true);
    }, 0);
  });
  // Back/forward cache: a restored page must not keep its buttons locked.
  window.addEventListener("pageshow", function (e) {
    if (!e.persisted) return;
    document.querySelectorAll("form[data-busy]").forEach(function (f) {
      f.removeAttribute("data-busy");
      f.querySelectorAll("button").forEach(function (b) { window.ExamDesk.busy(b, false); });
    });
  });

  // <select data-autosubmit> submits its form on change.
  document.addEventListener("change", function (e) {
    if (e.target.matches && e.target.matches("select[data-autosubmit]")) e.target.form.submit();
  });

  // Projector: click to go full screen.
  var fs = document.querySelector("[data-fullscreen]");
  if (fs) fs.addEventListener("click", function () {
    if (document.documentElement.requestFullscreen) document.documentElement.requestFullscreen().catch(function () {});
  });

  // Mark the current section in the staff nav.
  var best = null;
  document.querySelectorAll(".nav a[href]").forEach(function (a) {
    var path = a.getAttribute("href");
    if (location.pathname.indexOf(path) === 0 && (!best || path.length > best.getAttribute("href").length)) best = a;
  });
  if (best) { best.classList.add("active"); best.setAttribute("aria-current", "page"); }

  // Staff nav drawer (<= 768 px): aria-expanded, Esc and backdrop close,
  // focus kept inside while open and returned to the toggle on close.
  var toggle = document.querySelector("[data-nav-toggle]");
  var drawer = document.querySelector("[data-nav-drawer]");
  var backdrop = document.querySelector("[data-nav-backdrop]");
  if (toggle && drawer) {
    var mq = window.matchMedia("(max-width: 768px)");
    var focusable = function () {
      return Array.prototype.filter.call(
        drawer.querySelectorAll("a[href], button:not([disabled]), input, select, textarea, [tabindex]:not([tabindex='-1'])"),
        function (el) { return el.offsetParent !== null; }
      );
    };
    var animTimer = null;
    var animate = function () {
      drawer.classList.add("nav-anim");
      clearTimeout(animTimer);
      animTimer = setTimeout(function () { drawer.classList.remove("nav-anim"); }, 260);
    };
    var open = function () {
      animate();
      drawer.classList.add("open");
      drawer.setAttribute("role", "dialog");
      drawer.setAttribute("aria-modal", "true");
      if (backdrop) backdrop.hidden = false;
      toggle.setAttribute("aria-expanded", "true");
      toggle.setAttribute("aria-label", "Close menu");
      document.body.classList.add("nav-open");
      var items = focusable();
      if (items.length) items[0].focus();
    };
    var close = function (restore) {
      if (!drawer.classList.contains("open")) return;
      if (restore !== false) animate();
      drawer.classList.remove("open");
      drawer.removeAttribute("role");
      drawer.removeAttribute("aria-modal");
      if (backdrop) backdrop.hidden = true;
      toggle.setAttribute("aria-expanded", "false");
      toggle.setAttribute("aria-label", "Open menu");
      document.body.classList.remove("nav-open");
      if (restore !== false) toggle.focus();
    };
    toggle.addEventListener("click", function () {
      if (drawer.classList.contains("open")) close(); else open();
    });
    drawer.addEventListener("click", function (e) {
      if (e.target.closest("[data-nav-close]")) close();
    });
    if (backdrop) backdrop.addEventListener("click", function () { close(); });
    document.addEventListener("keydown", function (e) {
      if (!drawer.classList.contains("open")) return;
      if (e.key === "Escape") { e.preventDefault(); close(); return; }
      if (e.key !== "Tab") return;
      var items = focusable();
      if (!items.length) return;
      var first = items[0], last = items[items.length - 1];
      var inside = drawer.contains(document.activeElement);
      if (e.shiftKey && (document.activeElement === first || !inside)) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && (document.activeElement === last || !inside)) { e.preventDefault(); first.focus(); }
    });
    var onChange = function () { if (!mq.matches) close(false); };
    if (mq.addEventListener) mq.addEventListener("change", onChange); else if (mq.addListener) mq.addListener(onChange);
  }
})();
