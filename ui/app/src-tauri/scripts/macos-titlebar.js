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
        // Whether the page has a top bar decides the window style. Full screen only decides whether
        // that bar leaves room for the window buttons: a style change keeps the content's size, so
        // one made in full screen leaves the window a title bar shorter after it comes back.
        const headed = headers.size > 0 && desktop.matches;
        const fullscreen = headed && (await invoke("plugin:window|is_fullscreen"));
        if (requested) {
          if (shouldForce) forceSync = true;
          continue;
        }
        if (headed !== overlay || shouldForce) {
          await invoke("plugin:window|set_title_bar_style", { value: headed ? "Overlay" : "Transparent" });
          overlay = headed;
          if (overlay) everEnabled = true;
        }
        const inset = headed && !fullscreen;
        document.documentElement.toggleAttribute("data-mac-titlebar", inset);
        for (const header of headers) {
          if (inset) header.setAttribute("data-tauri-drag-region", "deep");
          else header.removeAttribute("data-tauri-drag-region");
        }
        // The window buttons are centred in the bar as this console draws it. It is reported in
        // full screen too, so they are in place the moment the window comes back.
        const bar = Array.from(headers, (header) => header.getBoundingClientRect().height).find((height) => height > 0);
        await invoke("app_set_titlebar_height", { height: headed && bar ? bar : null });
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

  window.addEventListener("meiva-window-fullscreen", function () {
    if (headers.size === 0 && !overlay && !everEnabled) return;
    void update(false);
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
