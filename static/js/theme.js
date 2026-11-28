(() => {
  "use strict";

  const STORAGE_KEY = "nexus-theme";
  const THEME_COLORS = { dark: "#070b12", light: "#eef3f9" };
  const root = document.documentElement;

  function storedTheme() {
    try {
      return window.localStorage.getItem(STORAGE_KEY) === "light" ? "light" : "dark";
    } catch (error) {
      return "dark";
    }
  }

  function updateControls(theme) {
    const label = theme === "light" ? "切换到黑色界面" : "切换到白色界面";
    document.querySelectorAll("[data-theme-toggle]").forEach((button) => {
      button.setAttribute("aria-label", label);
      button.setAttribute("title", label);
      button.setAttribute("aria-pressed", String(theme === "light"));
    });
  }

  function apply(theme, options = {}) {
    const resolved = theme === "light" ? "light" : "dark";
    root.setAttribute("data-theme", resolved);
    root.style.colorScheme = resolved;
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute("content", THEME_COLORS[resolved]);
    if (options.persist !== false) {
      try {
        window.localStorage.setItem(STORAGE_KEY, resolved);
      } catch (error) {
        // localStorage may be unavailable in hardened browser profiles
      }
    }
    updateControls(resolved);
    document.dispatchEvent(
      new CustomEvent("nexus:themechange", { detail: { theme: resolved } })
    );
  }

  function toggle() {
    apply(root.getAttribute("data-theme") === "light" ? "dark" : "light");
  }

  apply(storedTheme(), { persist: false });

  document.addEventListener("DOMContentLoaded", () => {
    updateControls(root.getAttribute("data-theme"));
    document.querySelectorAll("[data-theme-toggle]").forEach((button) => {
      button.addEventListener("click", toggle);
    });
  });

  window.addEventListener("storage", (event) => {
    if (event.key === STORAGE_KEY) apply(event.newValue, { persist: false });
  });

  window.NexusTheme = {
    apply,
    toggle,
    current: () => root.getAttribute("data-theme"),
  };
})();