// Sets <html data-theme> before the first paint, from the choice
// src/shared/theme/index.ts saves: "light" or "dark" in localStorage, or no
// entry to follow the OS. themeBoot.ts loads this file as a plain script in
// <head>; the app module repeats the same step when it starts.
(function () {
  var choice = null;
  try {
    choice = window.localStorage.getItem("dtxwiki.uiTheme");
  } catch {
    // Storage can be unavailable (private mode): follow the OS.
  }
  if (choice !== "light" && choice !== "dark") {
    var systemIsDark = Boolean(window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches);
    choice = systemIsDark ? "dark" : "light";
  }
  document.documentElement.setAttribute("data-theme", choice);
})();
