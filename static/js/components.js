// Form components, progressively enhanced over native controls (which stay the
// source of truth, so Django forms and server-side validation are unchanged):
// select/listbox, date and date-time picker, number stepper, file drop zone,
// plus small page behaviours (total marks, permission scope, extra MCQ options).
(function () {
  "use strict";
  var X = window.ExamDesk || {};
  var el = X.el, icon = X.icon;
  var uid = 0;
  function nextId(prefix) { uid += 1; return prefix + "-" + uid; }
  function placeBelowOrAbove(anchor, pop) {
    pop.classList.remove("up");
    var r = anchor.getBoundingClientRect();
    var below = window.innerHeight - r.bottom, above = r.top;
    if (below < Math.min(pop.offsetHeight, 320) + 12 && above > below) pop.classList.add("up");
  }

  // ------------------------------------------------------------------ select / listbox
  function enhanceSelect(wrap) {
    var select = wrap.querySelector("select");
    if (!select || select.multiple || select.classList.contains("is-enhanced")) return;
    var searchable = wrap.hasAttribute("data-searchable") || select.options.length > 12;
    var trigger = el("button", "select-trigger");
    trigger.type = "button";
    trigger.id = (select.id || nextId("sel")) + "-trigger";
    trigger.setAttribute("aria-haspopup", "listbox");
    trigger.setAttribute("aria-expanded", "false");
    var value = el("span", "value");
    trigger.appendChild(value);
    trigger.appendChild(icon("chevron-down"));
    var pop = el("div", "popover");
    pop.hidden = true;
    var search = null;
    if (searchable) {
      var sw = el("div", "listbox-search");
      search = el("input");
      search.type = "search"; search.placeholder = "Search…"; search.autocomplete = "off"; search.setAttribute("aria-label", "Filter options");
      sw.appendChild(search); pop.appendChild(sw);
    }
    var list = el("ul", "listbox");
    list.id = nextId("lb");
    list.setAttribute("role", "listbox");
    list.tabIndex = -1;
    pop.appendChild(list);
    trigger.setAttribute("aria-controls", list.id);
    if (search) search.setAttribute("aria-controls", list.id);

    var label = select.id ? document.querySelector('label[for="' + select.id + '"]') : null;
    if (label) {
      if (!label.id) label.id = nextId("lbl");
      label.setAttribute("for", trigger.id);
      list.setAttribute("aria-labelledby", label.id);
    } else if (select.getAttribute("aria-label")) {
      list.setAttribute("aria-label", select.getAttribute("aria-label"));
      trigger.setAttribute("aria-label", select.getAttribute("aria-label"));
    }
    select.classList.add("is-enhanced");
    select.tabIndex = -1;
    select.setAttribute("aria-hidden", "true");
    if (select.getAttribute("aria-invalid") === "true") trigger.setAttribute("aria-invalid", "true");
    if (select.getAttribute("aria-describedby")) trigger.setAttribute("aria-describedby", select.getAttribute("aria-describedby"));
    wrap.insertBefore(trigger, select);
    wrap.appendChild(pop);

    var items = [], active = -1, typed = "", typedAt = 0;
    function build() {
      list.textContent = "";
      items = [];
      Array.prototype.forEach.call(select.options, function (o, i) {
        var li = el("li", "option-item");
        li.id = list.id + "-o" + i;
        li.setAttribute("role", "option");
        li.setAttribute("aria-selected", o.selected ? "true" : "false");
        if (o.disabled) li.setAttribute("aria-disabled", "true");
        li.appendChild(icon("check"));
        li.appendChild(el("span", "", o.text));
        li._index = i;
        list.appendChild(li);
        items.push(li);
      });
    }
    function paintValue() {
      var o = select.options[select.selectedIndex];
      var empty = !o || o.value === "";
      value.textContent = o ? o.text : "";
      value.classList.toggle("placeholder", empty);
      trigger.disabled = select.disabled;
    }
    function visible() { return items.filter(function (li) { return !li.hidden; }); }
    function setActive(li) {
      items.forEach(function (x) { x.classList.toggle("is-active", x === li); });
      active = li ? items.indexOf(li) : -1;
      var owner = search || list;
      if (li) { owner.setAttribute("aria-activedescendant", li.id); li.scrollIntoView({ block: "nearest" }); }
      else owner.removeAttribute("aria-activedescendant");
    }
    function open() {
      if (!pop.hidden || select.disabled) return;
      build();
      pop.hidden = false;
      trigger.setAttribute("aria-expanded", "true");
      placeBelowOrAbove(trigger, pop);
      setActive(items[select.selectedIndex] || visible()[0]);
      if (search) { search.value = ""; filter(); search.focus(); } else list.focus();
      document.addEventListener("mousedown", outside, true);
    }
    function close(focusTrigger) {
      if (pop.hidden) return;
      pop.hidden = true;
      trigger.setAttribute("aria-expanded", "false");
      document.removeEventListener("mousedown", outside, true);
      if (focusTrigger) trigger.focus();
    }
    function outside(e) { if (!wrap.contains(e.target)) close(false); }
    function choose(li) {
      if (!li || li.getAttribute("aria-disabled") === "true") return;
      var changed = select.selectedIndex !== li._index;
      select.selectedIndex = li._index;
      paintValue();
      close(true);
      if (changed) select.dispatchEvent(new Event("change", { bubbles: true }));
    }
    function filter() {
      var q = search.value.trim().toLowerCase();
      var any = false;
      items.forEach(function (li) { var show = !q || li.textContent.toLowerCase().indexOf(q) >= 0; li.hidden = !show; if (show) any = true; });
      var none = list.querySelector(".option-empty");
      if (!any && !none) { none = el("li", "option-empty", "No match"); none.setAttribute("role", "presentation"); list.appendChild(none); }
      else if (any && none) none.remove();
      setActive(visible()[0] || null);
    }
    function move(delta, toEnd) {
      var vis = visible();
      if (!vis.length) return;
      var cur = vis.indexOf(items[active]);
      var i = toEnd === "start" ? 0 : toEnd === "end" ? vis.length - 1 : Math.max(0, Math.min(vis.length - 1, cur + delta));
      setActive(vis[i]);
    }
    function typeahead(ch) {
      var now = Date.now();
      typed = now - typedAt > 700 ? ch : typed + ch;
      typedAt = now;
      var vis = visible();
      var start = Math.max(0, vis.indexOf(items[active]) + (typed.length === 1 ? 1 : 0));
      var ordered = vis.slice(start).concat(vis.slice(0, start));
      for (var i = 0; i < ordered.length; i++) {
        if (ordered[i].textContent.toLowerCase().indexOf(typed) === 0) return ordered[i];
      }
      return null;
    }
    function keys(e) {
      if (e.key === "ArrowDown") { e.preventDefault(); move(1); }
      else if (e.key === "ArrowUp") { e.preventDefault(); move(-1); }
      else if (e.key === "Home" && !search) { e.preventDefault(); move(0, "start"); }
      else if (e.key === "End" && !search) { e.preventDefault(); move(0, "end"); }
      else if (e.key === "PageDown") { e.preventDefault(); move(8); }
      else if (e.key === "PageUp") { e.preventDefault(); move(-8); }
      else if (e.key === "Enter" || (e.key === " " && !search)) { e.preventDefault(); choose(items[active]); }
      else if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); close(true); }
      else if (e.key === "Tab") { close(false); }
      else if (!search && e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey) { var hit = typeahead(e.key.toLowerCase()); if (hit) setActive(hit); }
    }
    trigger.addEventListener("click", function () { if (pop.hidden) open(); else close(true); });
    trigger.addEventListener("keydown", function (e) {
      if (e.key === "ArrowDown" || e.key === "ArrowUp" || e.key === "Enter" || e.key === " ") { e.preventDefault(); open(); }
      else if (e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey) {
        build();
        active = select.selectedIndex;
        var hit = typeahead(e.key.toLowerCase());
        if (hit && hit._index !== select.selectedIndex) { select.selectedIndex = hit._index; paintValue(); select.dispatchEvent(new Event("change", { bubbles: true })); }
      }
    });
    list.addEventListener("keydown", keys);
    if (search) { search.addEventListener("keydown", keys); search.addEventListener("input", filter); }
    list.addEventListener("mousemove", function (e) { var li = e.target.closest(".option-item"); if (li && items[active] !== li) setActive(li); });
    list.addEventListener("click", function (e) { var li = e.target.closest(".option-item"); if (li) choose(li); });
    select.addEventListener("change", paintValue);
    paintValue();
  }

  // ------------------------------------------------------------------ date / date-time picker
  var MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"];
  var SHORT = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  function pad(n) { return (n < 10 ? "0" : "") + n; }
  function parseValue(v) {
    var m = /^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2}))?/.exec(v || "");
    if (!m) return null;
    return { y: +m[1], mo: +m[2] - 1, d: +m[3], h: m[4] ? +m[4] : null, mi: m[5] ? +m[5] : null };
  }
  function parseTyped(text, withTime) {
    text = (text || "").trim();
    if (!text) return "";
    var iso = /^(\d{4})-(\d{1,2})-(\d{1,2})(?:[ ,T]+(\d{1,2}):(\d{2}))?$/.exec(text);
    var dmy = /^(\d{1,2})[\/\-. ](\d{1,2}|[A-Za-z]{3,})[\/\-. ,]+(\d{4})(?:[ ,]+(\d{1,2}):(\d{2}))?$/.exec(text);
    var y, mo, d, h = 9, mi = 0;
    if (iso) { y = +iso[1]; mo = +iso[2] - 1; d = +iso[3]; if (iso[4]) { h = +iso[4]; mi = +iso[5]; } }
    else if (dmy) {
      d = +dmy[1]; y = +dmy[3];
      mo = /^\d+$/.test(dmy[2]) ? +dmy[2] - 1 : SHORT.map(function (s) { return s.toLowerCase(); }).indexOf(dmy[2].slice(0, 3).toLowerCase());
      if (dmy[4]) { h = +dmy[4]; mi = +dmy[5]; }
    } else return null;
    var date = new Date(y, mo, d);
    if (mo < 0 || date.getMonth() !== mo || date.getDate() !== d || h > 23 || mi > 59) return null;
    return y + "-" + pad(mo + 1) + "-" + pad(d) + (withTime ? "T" + pad(h) + ":" + pad(mi) : "");
  }
  function display(v, withTime) {
    var p = parseValue(v);
    if (!p) return "";
    return pad(p.d) + " " + SHORT[p.mo] + " " + p.y + (withTime && p.h !== null ? ", " + pad(p.h) + ":" + pad(p.mi) : "");
  }
  function enhanceDate(wrap) {
    var native = wrap.querySelector('input[type="date"], input[type="datetime-local"]');
    if (!native) return;
    var withTime = native.type === "datetime-local";
    var visibleInput = el("input");
    visibleInput.type = "text";
    visibleInput.autocomplete = "off";
    visibleInput.inputMode = "numeric";
    visibleInput.placeholder = withTime ? "DD Mon YYYY, HH:MM" : "DD Mon YYYY";
    visibleInput.id = native.id;
    native.id = native.id + "-value";
    ["aria-describedby", "aria-invalid", "required"].forEach(function (a) { if (native.hasAttribute(a)) visibleInput.setAttribute(a, native.getAttribute(a)); });
    native.type = "hidden";
    wrap.insertBefore(visibleInput, native);
    var btn = el("button", "icon-button datefield-trigger");
    btn.type = "button";
    btn.setAttribute("aria-label", "Choose date");
    btn.setAttribute("aria-haspopup", "dialog");
    btn.setAttribute("aria-expanded", "false");
    btn.appendChild(icon("calendar"));
    wrap.appendChild(btn);
    visibleInput.value = display(native.value, withTime);

    var pop = el("div", "popover calendar-pop");
    pop.hidden = true;
    pop.setAttribute("role", "dialog");
    pop.setAttribute("aria-label", "Choose date");
    wrap.appendChild(pop);
    var view, focusDay, hourIn, minIn;
    function current() {
      var p = parseValue(native.value);
      var now = new Date();
      return p || { y: now.getFullYear(), mo: now.getMonth(), d: now.getDate(), h: 9, mi: 0 };
    }
    function commit(y, mo, d, h, mi) {
      native.value = y + "-" + pad(mo + 1) + "-" + pad(d) + (withTime ? "T" + pad(h) + ":" + pad(mi) : "");
      visibleInput.value = display(native.value, withTime);
      visibleInput.removeAttribute("aria-invalid");
      native.dispatchEvent(new Event("change", { bubbles: true }));
    }
    function render() {
      pop.textContent = "";
      var head = el("div", "calendar-head");
      var prev = el("button", "icon-button"); prev.type = "button"; prev.setAttribute("aria-label", "Previous month"); prev.appendChild(icon("chevron-left"));
      var next = el("button", "icon-button"); next.type = "button"; next.setAttribute("aria-label", "Next month"); next.appendChild(icon("chevron-right"));
      var title = el("strong", "", MONTHS[view.mo] + " " + view.y); title.setAttribute("aria-live", "polite");
      head.appendChild(prev); head.appendChild(title); head.appendChild(next);
      pop.appendChild(head);
      var grid = el("div", "calendar-grid");
      grid.setAttribute("role", "grid");
      ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"].forEach(function (d) { var s = el("span", "dow", d); s.setAttribute("aria-hidden", "true"); grid.appendChild(s); });
      var first = new Date(view.y, view.mo, 1);
      var offset = (first.getDay() + 6) % 7;
      var start = new Date(view.y, view.mo, 1 - offset);
      var sel = parseValue(native.value), today = new Date();
      for (var i = 0; i < 42; i++) {
        var day = new Date(start.getFullYear(), start.getMonth(), start.getDate() + i);
        var b = el("button", "", day.getDate());
        b.type = "button";
        b.tabIndex = -1;
        b._date = day;
        b.setAttribute("aria-label", day.getDate() + " " + MONTHS[day.getMonth()] + " " + day.getFullYear());
        if (day.getMonth() !== view.mo) b.classList.add("out");
        if (day.toDateString() === today.toDateString()) b.classList.add("today");
        if (sel && day.getFullYear() === sel.y && day.getMonth() === sel.mo && day.getDate() === sel.d) b.setAttribute("aria-selected", "true");
        if (focusDay && day.toDateString() === focusDay.toDateString()) { b.classList.add("is-active"); b.tabIndex = 0; }
        grid.appendChild(b);
      }
      pop.appendChild(grid);
      var cur = current();
      if (withTime) {
        var t = el("div", "calendar-time");
        t.appendChild(el("span", "", "Time (IST)"));
        hourIn = el("input"); hourIn.type = "number"; hourIn.min = 0; hourIn.max = 23; hourIn.value = pad(cur.h === null ? 9 : cur.h); hourIn.setAttribute("aria-label", "Hour");
        minIn = el("input"); minIn.type = "number"; minIn.min = 0; minIn.max = 59; minIn.step = 5; minIn.value = pad(cur.mi === null ? 0 : cur.mi); minIn.setAttribute("aria-label", "Minute");
        t.appendChild(hourIn); t.appendChild(el("span", "", ":")); t.appendChild(minIn);
        pop.appendChild(t);
      }
      var foot = el("div", "calendar-foot");
      var todayBtn = el("button", "btn sm ghost", "Today"); todayBtn.type = "button";
      var clear = el("button", "btn sm ghost", "Clear"); clear.type = "button";
      foot.appendChild(todayBtn); foot.appendChild(clear);
      pop.appendChild(foot);
      prev.addEventListener("click", function () { shiftMonth(-1); });
      next.addEventListener("click", function () { shiftMonth(1); });
      grid.addEventListener("click", function (e) { var b2 = e.target.closest("button"); if (b2 && b2._date) pick(b2._date); });
      grid.addEventListener("keydown", gridKeys);
      todayBtn.addEventListener("click", function () { var n = new Date(); pick(n); });
      clear.addEventListener("click", function () { native.value = ""; visibleInput.value = ""; native.dispatchEvent(new Event("change", { bubbles: true })); close(true); });
      if (withTime) {
        [hourIn, minIn].forEach(function (inp) {
          inp.addEventListener("change", function () {
            var p = parseValue(native.value);
            if (!p) return;
            commit(p.y, p.mo, p.d, Math.max(0, Math.min(23, +hourIn.value || 0)), Math.max(0, Math.min(59, +minIn.value || 0)));
          });
          inp.addEventListener("keydown", function (e) { if (e.key === "Enter") { e.preventDefault(); inp.dispatchEvent(new Event("change")); close(true); } if (e.key === "Escape") { e.preventDefault(); close(true); } });
        });
      }
    }
    function shiftMonth(delta) {
      var d = new Date(view.y, view.mo + delta, 1);
      view = { y: d.getFullYear(), mo: d.getMonth() };
      focusDay = new Date(view.y, view.mo, Math.min(focusDay ? focusDay.getDate() : 1, new Date(view.y, view.mo + 1, 0).getDate()));
      render();
      focusActive();
    }
    function focusActive() { var a = pop.querySelector(".calendar-grid .is-active"); if (a) a.focus(); }
    function pick(date) {
      var h = withTime ? Math.max(0, Math.min(23, +hourIn.value || 0)) : 0, mi = withTime ? Math.max(0, Math.min(59, +minIn.value || 0)) : 0;
      commit(date.getFullYear(), date.getMonth(), date.getDate(), h, mi);
      if (withTime) { focusDay = date; view = { y: date.getFullYear(), mo: date.getMonth() }; render(); hourIn.focus(); }
      else close(true);
    }
    function gridKeys(e) {
      var delta = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -7, ArrowDown: 7 }[e.key];
      if (delta) { e.preventDefault(); moveTo(new Date(focusDay.getFullYear(), focusDay.getMonth(), focusDay.getDate() + delta)); }
      else if (e.key === "PageUp" || e.key === "PageDown") { e.preventDefault(); moveTo(new Date(focusDay.getFullYear(), focusDay.getMonth() + (e.key === "PageUp" ? -1 : 1), focusDay.getDate())); }
      else if (e.key === "Home") { e.preventDefault(); moveTo(new Date(focusDay.getFullYear(), focusDay.getMonth(), focusDay.getDate() - (focusDay.getDay() + 6) % 7)); }
      else if (e.key === "End") { e.preventDefault(); moveTo(new Date(focusDay.getFullYear(), focusDay.getMonth(), focusDay.getDate() + (6 - (focusDay.getDay() + 6) % 7))); }
      else if (e.key === "Enter" || e.key === " ") { e.preventDefault(); pick(focusDay); }
      else if (e.key === "Escape") { e.preventDefault(); close(true); }
    }
    function moveTo(d) {
      focusDay = d;
      view = { y: d.getFullYear(), mo: d.getMonth() };
      render();
      focusActive();
    }
    function open() {
      if (!pop.hidden) return;
      var c = current();
      view = { y: c.y, mo: c.mo };
      focusDay = new Date(c.y, c.mo, c.d);
      render();
      pop.hidden = false;
      btn.setAttribute("aria-expanded", "true");
      placeBelowOrAbove(visibleInput, pop);
      focusActive();
      document.addEventListener("mousedown", outside, true);
    }
    function close(focusInput) {
      if (pop.hidden) return;
      pop.hidden = true;
      btn.setAttribute("aria-expanded", "false");
      document.removeEventListener("mousedown", outside, true);
      if (focusInput) visibleInput.focus();
    }
    function outside(e) { if (!wrap.contains(e.target)) close(false); }
    pop.addEventListener("keydown", function (e) { if (e.key === "Escape") { e.preventDefault(); close(true); } });
    btn.addEventListener("click", function () { if (pop.hidden) open(); else close(true); });
    visibleInput.addEventListener("keydown", function (e) { if (e.key === "ArrowDown" && e.altKey || e.key === "ArrowDown" && !visibleInput.value) { e.preventDefault(); open(); } });
    visibleInput.addEventListener("change", function () {
      var v = parseTyped(visibleInput.value, withTime);
      if (v === null) { visibleInput.setAttribute("aria-invalid", "true"); return; }
      native.value = v;
      visibleInput.removeAttribute("aria-invalid");
      visibleInput.value = display(v, withTime);
      native.dispatchEvent(new Event("change", { bubbles: true }));
    });
  }

  // ------------------------------------------------------------------ number stepper
  function enhanceStepper(wrap) {
    var input = wrap.querySelector('input[type="number"]');
    if (!input || wrap.querySelector("button")) return;
    function make(dir) {
      var b = el("button");
      b.type = "button";
      b.tabIndex = -1;
      b.setAttribute("aria-label", (dir < 0 ? "Decrease " : "Increase ") + ((document.querySelector('label[for="' + input.id + '"]') || {}).textContent || "value"));
      b.appendChild(icon(dir < 0 ? "minus" : "plus"));
      b.addEventListener("click", function () {
        var step = parseFloat(input.step) || 1;
        var v = (parseFloat(input.value) || 0) + dir * step;
        if (input.min !== "" && v < +input.min) v = +input.min;
        if (input.max !== "" && v > +input.max) v = +input.max;
        input.value = v;
        input.dispatchEvent(new Event("input", { bubbles: true }));
        input.dispatchEvent(new Event("change", { bubbles: true }));
      });
      return b;
    }
    wrap.insertBefore(make(-1), input);
    wrap.appendChild(make(1));
  }

  // ------------------------------------------------------------------ file drop zone
  function enhanceDrop(zone) {
    var input = zone.querySelector('input[type="file"]');
    var name = zone.querySelector("[data-file-name]");
    if (!input) return;
    var show = function () { name.textContent = input.files && input.files.length ? input.files[0].name + " · " + Math.ceil(input.files[0].size / 1024) + " KB" : ""; };
    input.addEventListener("change", show);
    ["dragenter", "dragover"].forEach(function (t) { zone.addEventListener(t, function (e) { e.preventDefault(); zone.classList.add("is-over"); }); });
    ["dragleave", "drop"].forEach(function (t) { zone.addEventListener(t, function () { zone.classList.remove("is-over"); }); });
    zone.addEventListener("drop", function (e) {
      e.preventDefault();
      if (e.dataTransfer && e.dataTransfer.files.length) { input.files = e.dataTransfer.files; show(); }
    });
  }

  document.querySelectorAll("[data-select]").forEach(enhanceSelect);
  document.querySelectorAll("[data-datefield]").forEach(enhanceDate);
  document.querySelectorAll("[data-stepper]").forEach(enhanceStepper);
  document.querySelectorAll("[data-dropzone]").forEach(enhanceDrop);

  // ------------------------------------------------------------------ page behaviours
  // Examination form: live total marks.
  var nIn = document.querySelector("[data-marks-n]"), eachIn = document.querySelector("[data-marks-each]"), total = document.querySelector("[data-total-marks]");
  if (nIn && eachIn && total) {
    var paint = function () {
      var n = parseInt(nIn.value, 10), m = parseInt(eachIn.value, 10);
      total.textContent = n > 0 && m > 0 ? String(n * m) : "–";
    };
    nIn.addEventListener("input", paint); eachIn.addEventListener("input", paint); paint();
  }
  // Permission form: show only the scope picker that applies.
  var scope = document.querySelector('select[name="scope"]');
  if (scope && document.querySelector("[data-scope-field]")) {
    var sync = function () {
      document.querySelectorAll("[data-scope-field]").forEach(function (f) { f.hidden = f.getAttribute("data-scope-field") !== scope.value; });
    };
    scope.addEventListener("change", sync); sync();
  }
  // Question form: options 5 and 6 appear on demand.
  var addBtn = document.querySelector("[data-add-option]");
  if (addBtn) {
    var extras = Array.prototype.slice.call(document.querySelectorAll("[data-extra-option]"));
    extras.forEach(function (x) {
      var inp = x.querySelector('input[type="text"]');
      var radio = x.querySelector('input[type="radio"]');
      var err = x.nextElementSibling; if (inp && !inp.value && !(radio && radio.checked) && !(err && err.matches(".errorlist"))) x.hidden = true;
    });
    var refresh = function () { addBtn.hidden = !extras.some(function (x) { return x.hidden; }); };
    addBtn.addEventListener("click", function () {
      var next = extras.filter(function (x) { return x.hidden; })[0];
      if (next) { next.hidden = false; var i = next.querySelector('input[type="text"]'); if (i) i.focus(); }
      refresh();
    });
    refresh();
  }
})();
