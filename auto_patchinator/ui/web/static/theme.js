/* auto-patchinator GUI - picks the light or dark theme before the page paints.
   Loaded blocking in <head> (the CSP allows no inline script). The choice is the one
   saved in this browser ("dark" or "light"); without one it follows the system. */
(function () {
  "use strict";
  const KEY = "ap-theme";
  const media = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;

  function saved() {
    try {
      const v = window.localStorage.getItem(KEY);
      return v === "dark" || v === "light" ? v : "auto";
    } catch (err) {
      return "auto";  // storage blocked: follow the system
    }
  }

  function apply() {
    const pref = saved();
    const dark = pref === "dark" || (pref === "auto" && media !== null && media.matches);
    document.documentElement.dataset.theme = dark ? "dark" : "light";
    return pref;
  }

  // pref: "auto", "dark" or "light". Returns the preference in effect.
  function setPreference(pref) {
    try {
      if (pref === "dark" || pref === "light") window.localStorage.setItem(KEY, pref);
      else window.localStorage.removeItem(KEY);
    } catch (err) { /* not saved, still applied below for this page */ }
    if (pref === "dark" || pref === "light") {
      document.documentElement.dataset.theme = pref;
      return pref;
    }
    return apply();
  }

  apply();
  if (media !== null) {
    const follow = () => { if (saved() === "auto") apply(); };
    if (media.addEventListener) media.addEventListener("change", follow);
    else if (media.addListener) media.addListener(follow);
  }
  window.apTheme = { preference: saved, set: setPreference };
})();
