// ExamDesk shared UI: helpers, toasts, dialogs, confirm forms, the staff shell
// (drawer, menus, notifications, command palette, theme). No framework, no inline
// handlers (strict CSP). Everything here is progressive: pages work without it.
(function () {
  "use strict";

  var ICONS = document.body.getAttribute("data-icons") || "/static/img/icons.svg";
  function csrfToken() {
    var meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.getAttribute("content") : "";
  }
  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = String(text);
    return e;
  }
  function icon(name, cls) {
    var ns = "http://www.w3.org/2000/svg";
    var svg = document.createElementNS(ns, "svg");
    svg.setAttribute("class", "icon" + (cls ? " " + cls : ""));
    svg.setAttribute("aria-hidden", "true");
    svg.setAttribute("focusable", "false");
    var use = document.createElementNS(ns, "use");
    use.setAttribute("href", ICONS + "#" + name);
    svg.appendChild(use);
    return svg;
  }

  // ------------------------------------------------------------------ toasts
  function region() {
    var r = document.getElementById("toasts");
    if (!r) { r = el("div", "toast-region"); r.id = "toasts"; r.setAttribute("role", "status"); r.setAttribute("aria-live", "polite"); document.body.appendChild(r); }
    return r;
  }
  function dismiss(t) {
    if (!t || t.classList.contains("is-leaving")) return;
    t.classList.add("is-leaving");
    setTimeout(function () { t.remove(); }, 180);
  }
  function toast(message, kind) {
    var t = el("div", "toast " + (kind || "info"));
    t.appendChild(el("span", "msg", message));
    var close = el("button", "icon-button");
    close.type = "button"; close.setAttribute("aria-label", "Dismiss"); close.setAttribute("data-dismiss", "");
    close.appendChild(icon("x", "sm"));
    t.appendChild(close);
    region().appendChild(t);
    if (kind !== "error") setTimeout(function () { dismiss(t); }, 6000);
    return t;
  }
  document.querySelectorAll(".toast[data-autohide]").forEach(function (t) {
    if (!t.classList.contains("error")) setTimeout(function () { dismiss(t); }, 6000);
  });
  document.addEventListener("click", function (e) {
    var d = e.target.closest(".toast [data-dismiss]");
    if (d) dismiss(d.closest(".toast"));
  });

  // ------------------------------------------------------------------ dialogs
  // ExamDesk.dialog({title, eyebrow, body (text or Node), confirm, cancel, danger, input:{label, value, type, min, max, help}})
  // resolves with true / the input value, or null when cancelled.
  function dialog(opts) {
    return new Promise(function (resolve) {
      var d = el("dialog", "dialog");
      d.setAttribute("aria-labelledby", "dlg-title");
      var head = el("div", "dialog-head");
      var titles = el("div");
      if (opts.eyebrow) titles.appendChild(el("div", "eyebrow", opts.eyebrow));
      var h = el("h2", "", opts.title || "Are you sure?"); h.id = "dlg-title";
      titles.appendChild(h); head.appendChild(titles); d.appendChild(head);
      var body = el("div", "dialog-body");
      if (opts.body) body.appendChild(typeof opts.body === "string" ? el("p", "", opts.body) : opts.body);
      var input = null, err = null;
      if (opts.input) {
        var field = el("div", "field");
        var label = el("label", "", opts.input.label || "Value"); label.setAttribute("for", "dlg-input");
        input = el("input"); input.id = "dlg-input"; input.type = opts.input.type || "text";
        if (opts.input.value !== undefined) input.value = opts.input.value;
        if (opts.input.min !== undefined) input.min = opts.input.min;
        if (opts.input.max !== undefined) input.max = opts.input.max;
        if (opts.input.type === "number") input.inputMode = "numeric";
        field.appendChild(label); field.appendChild(input);
        if (opts.input.help) field.appendChild(el("span", "help", opts.input.help));
        err = el("p", "field-error"); err.hidden = true; err.setAttribute("role", "alert"); field.appendChild(err);
        body.appendChild(field);
      }
      d.appendChild(body);
      var actions = el("div", "dialog-actions");
      var cancel = el("button", "btn ghost", opts.cancel || "Cancel"); cancel.type = "button";
      var ok = el("button", "btn " + (opts.danger ? "danger" : "primary"), opts.confirm || "Confirm"); ok.type = "button";
      actions.appendChild(cancel); actions.appendChild(ok); d.appendChild(actions);
      document.body.appendChild(d);
      var done = false;
      function finish(value) { if (done) return; done = true; d.close(); d.remove(); resolve(value); }
      cancel.addEventListener("click", function () { finish(null); });
      d.addEventListener("cancel", function (e) { e.preventDefault(); finish(null); });
      d.addEventListener("click", function (e) { if (e.target === d) finish(null); });
      function accept() {
        if (input) {
          var v = input.value.trim();
          if (opts.input.validate) { var msg = opts.input.validate(v); if (msg) { err.textContent = msg; err.hidden = false; input.setAttribute("aria-invalid", "true"); input.focus(); return; } }
          finish(v);
        } else finish(true);
      }
      ok.addEventListener("click", accept);
      if (input) input.addEventListener("keydown", function (e) { if (e.key === "Enter") { e.preventDefault(); accept(); } });
      d.showModal();
      (input || (opts.danger ? cancel : ok)).focus();
    });
  }

  window.ExamDesk = {
    csrf: csrfToken,
    el: el,
    icon: icon,
    toast: toast,
    dialog: dialog,
    confirm: function (opts) { return dialog(opts).then(function (v) { return v === true; }); },
    postForm: function (url, data) {
      var body = new URLSearchParams();
      Object.keys(data || {}).forEach(function (k) { body.append(k, data[k]); });
      return fetch(url, {
        method: "POST", credentials: "same-origin",
        headers: { "X-CSRFToken": csrfToken(), "Content-Type": "application/x-www-form-urlencoded" },
        body: body.toString()
      }).then(function (r) { return r.json().then(function (j) { j._status = r.status; return j; }); });
    },
    busy: function (btn, on) {
      if (!btn) return;
      btn.disabled = !!on;
      btn.classList.toggle("is-loading", !!on);
      if (on) btn.setAttribute("aria-busy", "true"); else btn.removeAttribute("aria-busy");
    }
  };

  // <form data-confirm="..."> asks in a dialog before submitting. Every real POST then
  // locks its buttons so a double click cannot post twice.
  document.addEventListener("submit", function (e) {
    var form = e.target;
    if (e.defaultPrevented || !form.getAttribute) return;
    var msg = form.getAttribute("data-confirm");
    if (msg && form.getAttribute("data-confirmed") !== "1") {
      e.preventDefault();
      var submitter = e.submitter;
      dialog({
        title: form.getAttribute("data-confirm-title") || "Please confirm", body: msg,
        confirm: form.getAttribute("data-confirm-label") || "Confirm", danger: form.hasAttribute("data-confirm-danger")
      }).then(function (ok) {
        if (!ok) return;
        form.setAttribute("data-confirmed", "1");
        if (form.requestSubmit) form.requestSubmit(submitter || undefined); else form.submit();
      });
      return;
    }
    if (form.getAttribute("data-busy") === "1") { e.preventDefault(); return; }
    if ((form.getAttribute("method") || "get").toLowerCase() !== "post") return;
    form.setAttribute("data-busy", "1");
    var clicked = e.submitter || form.querySelector("button[type=submit], button:not([type])");
    setTimeout(function () {
      form.querySelectorAll("button[type=submit], button:not([type])").forEach(function (b) { b.disabled = true; });
      window.ExamDesk.busy(clicked, true);
    }, 0);
  });
  window.addEventListener("pageshow", function (e) {
    if (!e.persisted) return;
    document.querySelectorAll("form[data-busy], form[data-confirmed]").forEach(function (f) {
      f.removeAttribute("data-busy"); f.removeAttribute("data-confirmed");
      f.querySelectorAll("button").forEach(function (b) { window.ExamDesk.busy(b, false); });
    });
  });

  // <select data-autosubmit> submits its form on change.
  document.addEventListener("change", function (e) {
    if (e.target.matches && e.target.matches("select[data-autosubmit]") && e.target.form) {
      if (e.target.form.requestSubmit) e.target.form.requestSubmit(); else e.target.form.submit();
    }
  });

  // Projector: click to go full screen.
  var fs = document.querySelector("[data-fullscreen]");
  if (fs) fs.addEventListener("click", function () {
    if (document.documentElement.requestFullscreen) document.documentElement.requestFullscreen().catch(function () {});
  });

  // ------------------------------------------------------------------ theme
  var themeBtn = document.querySelector("[data-theme-toggle]");
  function paintThemeLabel() {
    if (!themeBtn) return;
    var dark = document.documentElement.getAttribute("data-theme") === "dark";
    themeBtn.setAttribute("aria-label", themeBtn.getAttribute(dark ? "data-label-dark" : "data-label-light"));
    themeBtn.setAttribute("aria-pressed", dark ? "true" : "false");
  }
  if (themeBtn) {
    paintThemeLabel();
    themeBtn.addEventListener("click", function () {
      var next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      try { localStorage.setItem("examdesk-theme", next); } catch (err) { /* ignore */ }
      paintThemeLabel();
    });
  }

  // ------------------------------------------------------------------ current page in the nav
  (function () {
    var links = Array.prototype.slice.call(document.querySelectorAll(".nav-link[href]"));
    if (!links.length) return;
    var here = location.pathname, search = location.search, best = null, bestScore = -1;
    var params = new URLSearchParams(search);
    links.forEach(function (a) {
      var url = new URL(a.getAttribute("href"), location.href);
      var score = -1;
      if (a.hasAttribute("data-nav-exact")) { if (url.pathname === here) score = 1000; }
      else if (here.indexOf(url.pathname) === 0) {
        score = url.pathname.length;
        if (url.search) {
          var want = new URLSearchParams(url.search), ok = true;
          want.forEach(function (v, k) { if (params.get(k) !== v) ok = false; });
          score = ok ? score + 100 : -1;
        } else if (url.pathname === here && params.get("view") && params.get("view") !== "all") score -= 1;
      }
      var also = a.getAttribute("data-nav-also");
      if (also && here.indexOf(also) === 0) score = Math.max(score, also.length);
      if (score > bestScore) { bestScore = score; best = a; }
    });
    if (best && bestScore >= 0) best.setAttribute("aria-current", "page");
  })();

  // ------------------------------------------------------------------ drawer (<= 768 px)
  var drawer = document.querySelector("[data-drawer]");
  var opener = document.querySelector("[data-drawer-open]");
  var backdrop = document.querySelector("[data-drawer-backdrop]");
  if (drawer && opener) {
    var mq = window.matchMedia("(max-width: 768px)");
    var focusables = function () {
      return Array.prototype.filter.call(drawer.querySelectorAll("a[href], button:not([disabled])"), function (x) { return x.offsetParent !== null; });
    };
    var open = function () {
      drawer.classList.add("open");
      drawer.setAttribute("role", "dialog"); drawer.setAttribute("aria-modal", "true");
      if (backdrop) backdrop.hidden = false;
      opener.setAttribute("aria-expanded", "true");
      document.body.style.overflow = "hidden";
      var items = focusables(); if (items.length) items[0].focus();
    };
    var close = function (restore) {
      if (!drawer.classList.contains("open")) return;
      drawer.classList.remove("open");
      drawer.removeAttribute("role"); drawer.removeAttribute("aria-modal");
      if (backdrop) backdrop.hidden = true;
      opener.setAttribute("aria-expanded", "false");
      document.body.style.overflow = "";
      if (restore !== false) opener.focus();
    };
    opener.addEventListener("click", function () { if (drawer.classList.contains("open")) close(); else open(); });
    drawer.addEventListener("click", function (e) { if (e.target.closest("[data-drawer-close]")) close(); });
    if (backdrop) backdrop.addEventListener("click", function () { close(); });
    document.addEventListener("keydown", function (e) {
      if (!drawer.classList.contains("open")) return;
      if (e.key === "Escape") { e.preventDefault(); close(); return; }
      if (e.key !== "Tab") return;
      var items = focusables(); if (!items.length) return;
      var first = items[0], last = items[items.length - 1];
      if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    });
    var onChange = function () { if (!mq.matches) close(false); };
    if (mq.addEventListener) mq.addEventListener("change", onChange);
  }

  // ------------------------------------------------------------------ menus (account, notifications)
  var openMenu = null;
  function closeMenu(focusButton) {
    if (!openMenu) return;
    openMenu.menu.hidden = true;
    openMenu.button.setAttribute("aria-expanded", "false");
    if (focusButton) openMenu.button.focus();
    openMenu = null;
  }
  document.querySelectorAll("[data-menu-button]").forEach(function (button) {
    var menu = document.getElementById(button.getAttribute("aria-controls"));
    if (!menu) return;
    button.addEventListener("click", function (e) {
      e.stopPropagation();
      var wasOpen = openMenu && openMenu.menu === menu;
      closeMenu(false);
      if (wasOpen) return;
      menu.hidden = false;
      button.setAttribute("aria-expanded", "true");
      openMenu = { menu: menu, button: button };
      menu.dispatchEvent(new CustomEvent("menu:open"));
      var first = menu.querySelector("a[href], button");
      if (first && !menu.classList.contains("notif-menu")) first.focus();
    });
  });
  document.addEventListener("click", function (e) { if (openMenu && !openMenu.menu.contains(e.target)) closeMenu(false); });
  document.addEventListener("keydown", function (e) {
    if (!openMenu) return;
    if (e.key === "Escape") { e.preventDefault(); closeMenu(true); return; }
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      var items = Array.prototype.slice.call(openMenu.menu.querySelectorAll("a[href], button"));
      if (!items.length) return;
      e.preventDefault();
      var i = items.indexOf(document.activeElement);
      i = e.key === "ArrowDown" ? (i + 1) % items.length : (i <= 0 ? items.length - 1 : i - 1);
      items[i].focus();
    }
  });

  // ------------------------------------------------------------------ notifications (security alerts)
  var notifRoot = document.querySelector("[data-notifications]");
  if (notifRoot) {
    var url = notifRoot.getAttribute("data-notifications");
    var list = notifRoot.querySelector("[data-notif-list]");
    var dot = notifRoot.querySelector("[data-notif-count]");
    var menuEl = notifRoot.querySelector(".menu");
    var SEEN = "examdesk-alerts-seen";
    var seen = 0;
    try { seen = parseInt(localStorage.getItem(SEEN) || "0", 10) || 0; } catch (e) { seen = 0; }
    var latest = 0, items = [];
    var render = function () {
      list.textContent = "";
      if (!items.length) {
        var empty = el("div", "empty compact"); empty.appendChild(icon("shield")); empty.appendChild(el("strong", "", "No alerts"));
        empty.appendChild(el("p", "", "Locks, automatic submits and refused sign-ins of the last 24 hours appear here."));
        list.appendChild(empty);
      }
      var unread = 0;
      items.forEach(function (n) {
        var at = Date.parse(n.at);
        var a = el("a", "notif-item" + (at > seen ? " unread" : ""));
        a.href = n.url;
        a.appendChild(el("span", "mark" + (n.tone === "alert" ? " alert" : "")));
        var what = el("span"); what.appendChild(el("strong", "", n.title)); what.appendChild(el("span", "", n.detail));
        a.appendChild(what);
        var t = el("time", "", n.time); t.setAttribute("datetime", n.at); a.appendChild(t);
        list.appendChild(a);
        if (at > seen) unread++;
      });
      dot.hidden = !unread;
      dot.textContent = unread > 9 ? "9+" : String(unread);
      notifRoot.querySelector("[data-menu-button]").setAttribute("aria-label", "Security alerts" + (unread ? " (" + unread + " new)" : ""));
    };
    var load = function () {
      fetch(url, { credentials: "same-origin", cache: "no-store" }).then(function (r) { return r.json(); }).then(function (data) {
        var prevLatest = latest;
        items = data.items || [];
        latest = items.length ? Date.parse(items[0].at) : 0;
        if (prevLatest && latest > prevLatest && items[0]) toast(items[0].title + " · " + items[0].detail, "warning");
        render();
      }).catch(function () { /* keep the last list */ });
    };
    menuEl.addEventListener("menu:open", function () {
      seen = Math.max(seen, latest);
      try { localStorage.setItem(SEEN, String(seen)); } catch (e) { /* ignore */ }
      setTimeout(render, 1200);
    });
    load();
    setInterval(load, 30000);
  }

  // ------------------------------------------------------------------ command palette (Ctrl/Cmd+K)
  var palette = document.getElementById("palette");
  if (palette) {
    var input = palette.querySelector("[data-palette-input]");
    var results = palette.querySelector("[data-palette-results]");
    var searchUrl = palette.getAttribute("data-search");
    var active = -1, entries = [], timer = null, seq = 0;
    var paint = function (data) {
      results.textContent = "";
      entries = [];
      var group = null;
      (data.results || []).forEach(function (r, i) {
        if (r.group !== group) { group = r.group; var g = el("div", "palette-group", group); g.setAttribute("role", "presentation"); results.appendChild(g); }
        var a = el("a", "palette-item");
        a.href = r.url; a.id = "pal-" + i; a.setAttribute("role", "option");
        a.appendChild(icon(r.icon || "arrow-right"));
        a.appendChild(el("span", "", r.title));
        if (r.meta) a.appendChild(el("span", "meta", r.meta));
        results.appendChild(a);
        entries.push(a);
      });
      if (!entries.length) { var e = el("div", "empty compact"); e.appendChild(el("strong", "", "No results")); e.appendChild(el("p", "", "Try a page name, an examination title or code" + (input.placeholder.indexOf("students") >= 0 ? ", or a student's roll number." : "."))); results.appendChild(e); }
      setActive(entries.length ? 0 : -1);
    };
    var setActive = function (i) {
      entries.forEach(function (x, k) { x.classList.toggle("is-active", k === i); x.setAttribute("aria-selected", k === i ? "true" : "false"); });
      active = i;
      if (i >= 0) { input.setAttribute("aria-activedescendant", entries[i].id); entries[i].scrollIntoView({ block: "nearest" }); }
      else input.removeAttribute("aria-activedescendant");
    };
    var query = function () {
      var mine = ++seq;
      fetch(searchUrl + "?q=" + encodeURIComponent(input.value), { credentials: "same-origin", cache: "no-store" })
        .then(function (r) { return r.json(); }).then(function (d) { if (mine === seq) paint(d); }).catch(function () {});
    };
    var openPalette = function () {
      if (palette.open) return;
      input.value = "";
      palette.showModal();
      input.focus();
      query();
    };
    document.querySelectorAll("[data-palette-open]").forEach(function (b) { b.addEventListener("click", openPalette); });
    document.addEventListener("keydown", function (e) {
      if ((e.ctrlKey || e.metaKey) && (e.key === "k" || e.key === "K")) { e.preventDefault(); if (palette.open) palette.close(); else openPalette(); }
      else if (e.key === "/" && !palette.open && !/^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement.tagName) && !document.activeElement.isContentEditable) { e.preventDefault(); openPalette(); }
    });
    input.addEventListener("input", function () { clearTimeout(timer); timer = setTimeout(query, 120); });
    input.addEventListener("keydown", function (e) {
      if (e.key === "ArrowDown") { e.preventDefault(); if (entries.length) setActive((active + 1) % entries.length); }
      else if (e.key === "ArrowUp") { e.preventDefault(); if (entries.length) setActive(active <= 0 ? entries.length - 1 : active - 1); }
      else if (e.key === "Enter") { e.preventDefault(); if (active >= 0) location.assign(entries[active].href); }
    });
    palette.addEventListener("click", function (e) { if (e.target === palette) palette.close(); });
  }
})();
