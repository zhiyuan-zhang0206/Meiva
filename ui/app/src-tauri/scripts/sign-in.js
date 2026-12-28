// Signs the console back in when its session ends, injected into every page the app loads.
//
// The console moves to its login page inside the same document, which native navigation hooks do
// not see. Each arrival there asks the app once for a native login, never while one is running.
// When the app has none to offer or it fails, the login page stays for the user.
(function () {
  if (window.__MEIVA_APP_SIGN_IN__) return;
  window.__MEIVA_APP_SIGN_IN__ = true;

  const app = window.__MEIVA_APP__;
  if (!app || window.top !== window) return;
  if (location.protocol === "tauri:" || location.hostname === "tauri.localhost") return;
  const onLoginPage = () => location.pathname === "/login";
  let arrived = false;
  let running = false;

  async function signIn() {
    running = true;
    try {
      const signedIn = await app.invoke("app_sign_in");
      // The login page sends a signed-in session back to the conversation it came from.
      if (signedIn && onLoginPage()) location.reload();
    } catch (error) {
      console.error("[meiva-app] could not sign in again", error);
    } finally {
      running = false;
    }
  }

  function follow() {
    const before = arrived;
    arrived = onLoginPage();
    if (arrived && !before && !running) void signIn();
  }

  for (const method of ["pushState", "replaceState"]) {
    const original = history[method];
    history[method] = function (...args) {
      original.apply(this, args);
      follow();
    };
  }
  window.addEventListener("popstate", follow);
  follow();
})();
