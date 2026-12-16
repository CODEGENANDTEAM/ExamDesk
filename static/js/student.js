// Student dashboard: server-synced countdown to the start. When the warning screen
// opens (one minute before T0) this browser, if it holds the seat, goes to the exam
// page so nobody misses the mandatory warning.
(function () {
  "use strict";
  var card = document.getElementById("exam-card");
  if (!card) return;
  var clock = card.querySelector("[data-countdown]");
  var startsAt = Date.now() + (parseInt(card.getAttribute("data-starts-in"), 10) || 0) * 1000;
  var warnAt = Date.now() + (parseInt(card.getAttribute("data-warning-in"), 10) || 0) * 1000;
  var seat = card.getAttribute("data-has-seat") === "1";
  var target = card.getAttribute("data-write");
  var moved = false;
  function fmt(sec) {
    var h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
    return (h ? h + ":" + (m < 10 ? "0" : "") : "") + m + ":" + (s < 10 ? "0" : "") + s;
  }
  function tick() {
    var now = Date.now();
    if (clock) clock.textContent = fmt(Math.max(0, Math.round((startsAt - now) / 1000)));
    if (card.getAttribute("data-state") === "upcoming" && seat && !moved && now >= warnAt) {
      moved = true;
      window.location.assign(target);
    }
  }
  tick();
  setInterval(tick, 1000);
})();
