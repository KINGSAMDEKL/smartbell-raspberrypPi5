/* SmartBell theme bootstrap — runs ASAP to avoid flash of wrong theme.
   Stored value is one of: light | dark | system | oled
   "system" follows the OS preference. */
(function () {
  const KEY = "smartbell-theme";
  function resolve(pref) {
    if (pref === "system") {
      return window.matchMedia &&
        window.matchMedia("(prefers-color-scheme: light)").matches
        ? "light"
        : "dark";
    }
    return pref;
  }
  function apply(pref) {
    document.documentElement.setAttribute("data-theme", resolve(pref));
    document.documentElement.setAttribute("data-theme-pref", pref);
  }
  const saved = localStorage.getItem(KEY) || "dark";
  apply(saved);

  // React to OS changes when in "system" mode
  if (window.matchMedia) {
    window.matchMedia("(prefers-color-scheme: light)").addEventListener(
      "change",
      () => {
        const pref = localStorage.getItem(KEY) || "dark";
        if (pref === "system") apply(pref);
      }
    );
  }

  // Expose a global setter used by Settings
  window.SmartBellTheme = {
    set(pref) {
      localStorage.setItem(KEY, pref);
      apply(pref);
    },
    get() {
      return localStorage.getItem(KEY) || "dark";
    },
  };
})();
