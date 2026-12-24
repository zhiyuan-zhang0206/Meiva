(function () {
  const app = window.__MEIVA_APP__;
  if (!app) return;

  const headers = new Set();
  const desktop = window.matchMedia("(min-width: 768px)");
  let overlay = false;
  let everEnabled = false;
  let running = false;
  let requested = false;
  let forceSync = false;

  async function update(force) {
    if (force) forceSync = true;
    requested = true;
    if (running) return;
    running = true;
    try {
      const invoke = window.__MEIVA_APP__.invoke;
      do {
        requested = false;
        const shouldForce = forceSync;
        forceSync = false;
        const eligible = headers.size > 0 && desktop.matches;
        const enabled = eligible && !(await invoke("plugin:window|is_fullscreen"));
        if (requested) {
          if (shouldForce) forceSync = true;
          continue;
        }
        if (enabled !== overlay || shouldForce) {
          await invoke("plugin:window|set_title_bar_style", { value: enabled ? "Overlay" : "Transparent" });
          overlay = enabled;
          if (overlay) everEnabled = true;
        }
        document.documentElement.toggleAttribute("data-mac-titlebar", overlay);
        for (const header of headers) {
          if (overlay) header.setAttribute("data-tauri-drag-region", "deep");
          else header.removeAttribute("data-tauri-drag-region");
        }
        // The window buttons are centred in the bar as this console draws it.
        const bar = Array.from(headers, (header) => header.getBoundingClientRect().height).find((height) => height > 0);
        await invoke("app_set_titlebar_height", { height: overlay && bar ? bar : null });
      } while (requested);
    } catch (error) {
      console.error("[meiva-app] could not update the macOS title bar", error);
    } finally {
      running = false;
    }
  }

  function onBreakpointChange() {
    void update(false);
  }

  window.addEventListener("meiva-window-fullscreen", function (event) {
    if (headers.size === 0 && !overlay && !everEnabled) return;
    void update(Boolean(event && event.detail && event.detail.force));
  });

  window.addEventListener("pageshow", function (event) {
    if (event && event.persisted && (headers.size > 0 || overlay || everEnabled)) {
      void update(true);
    }
  });

  app.attachTitlebar = function (header) {
    if (!header) return function () {};
    headers.add(header);
    if (headers.size === 1) desktop.addEventListener("change", onBreakpointChange);
    void update(false);
    return function () {
      headers.delete(header);
      header.removeAttribute("data-tauri-drag-region");
      if (headers.size === 0) desktop.removeEventListener("change", onBreakpointChange);
      void update(false);
    };
  };
})();
