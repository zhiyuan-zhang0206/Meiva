// The window's title bar lies over the page for the life of the window. A page with a top bar
// fills it. Any other page gets a clear strip there to drag the window by.
(function () {
  const app = window.__MEIVA_APP__;
  if (!app) return;

  const headers = new Set();
  const strip = document.createElement("div");
  strip.setAttribute("data-tauri-drag-region", "");
  // As tall as a native title bar. Low, so that whatever a page raises above its content
  // (dialogs, toasts, the update banner) keeps its clicks.
  strip.style.cssText = "position:fixed;top:0;left:0;right:0;height:28px;z-index:1";
  let running = false;
  let requested = false;

  function placeStrip() {
    if (headers.size === 0) document.body.appendChild(strip);
    else strip.remove();
  }

  async function update() {
    requested = true;
    if (running) return;
    running = true;
    try {
      const invoke = window.__MEIVA_APP__.invoke;
      do {
        requested = false;
        // In full screen there are no window buttons for the bar to leave room for.
        const inset = headers.size > 0 && !(await invoke("plugin:window|is_fullscreen"));
        if (requested) continue;
        document.documentElement.toggleAttribute("data-mac-titlebar", inset);
        for (const header of headers) {
          if (inset) header.setAttribute("data-tauri-drag-region", "deep");
          else header.removeAttribute("data-tauri-drag-region");
        }
        // The window buttons are centred in the bar as this console draws it. It is reported in
        // full screen too, so they are in place the moment the window comes back.
        const bar = Array.from(headers, (header) => header.getBoundingClientRect().height).find((height) => height > 0);
        await invoke("app_set_titlebar_height", { height: bar || null });
      } while (requested);
    } catch (error) {
      console.error("[meiva-app] could not update the macOS title bar", error);
    } finally {
      running = false;
    }
  }

  function refresh() {
    if (headers.size > 0) void update();
  }

  if (document.body) placeStrip();
  else document.addEventListener("DOMContentLoaded", placeStrip);
  window.addEventListener("meiva-window-fullscreen", refresh);
  window.addEventListener("pageshow", function (event) {
    if (event && event.persisted) refresh();
  });

  app.attachTitlebar = function (header) {
    if (!header) return function () {};
    headers.add(header);
    placeStrip();
    void update();
    return function () {
      headers.delete(header);
      header.removeAttribute("data-tauri-drag-region");
      placeStrip();
      void update();
    };
  };
})();
