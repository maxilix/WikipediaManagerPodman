// Loaded synchronously in <head>: applies the theme before the page is drawn, so there
// is no white flash in dark mode. The choice lives in this browser's localStorage
// (common.js); without one, the system setting is followed.
(function () {
  var theme = null;
  try { theme = localStorage.getItem("theme"); } catch (e) { /* storage disabled */ }
  if (theme !== "light" && theme !== "dark") {
    theme = matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  }
  document.documentElement.dataset.theme = theme;
})();
