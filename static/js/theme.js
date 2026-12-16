// Loaded in <head> (external, CSP-safe) so the theme applies before first paint.
// Student pages, the projector and the exam screen are locked to the light theme
// (data-theme-lock); staff pages follow the saved choice, else the OS preference.
(function () {
  var root = document.documentElement;
  if (root.hasAttribute("data-theme-lock")) { root.setAttribute("data-theme", root.getAttribute("data-theme-lock") || "light"); return; }
  var saved = null;
  try { saved = localStorage.getItem("examdesk-theme"); } catch (e) { /* storage blocked */ }
  var dark = saved ? saved === "dark" : !!(window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches);
  root.setAttribute("data-theme", dark ? "dark" : "light");
})();
