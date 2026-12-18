const RELOAD_KEY = "meiva:next-asset-reload";
const RELOAD_WINDOW_MS = 60_000;

function isNextAsset(source: string, origin: string): boolean {
  if (!URL.canParse(source, origin)) return false;
  const url = new URL(source, origin);
  return url.origin === origin && url.pathname.startsWith("/_next/static/");
}

function isChunkError(error: unknown, origin: string): boolean {
  if (!(error instanceof Error)) return false;
  if (error.name === "ChunkLoadError") return true;

  // Turbopack and native import() failures identify the requested module URL.
  const source = /^(?:Failed to load chunk |(?:Failed to fetch|Error loading) dynamically imported module: )(\S+)/i
    .exec(error.message)?.[1];
  return source !== undefined && isNextAsset(source, origin);
}

export function installNextAssetRecovery(
  page: Window,
  now: () => number,
  reload: () => void,
): () => void {
  let reloading = false;
  function recover() {
    if (reloading) return;
    const time = now();
    try {
      const storage = page.sessionStorage;
      const lastReload = storage.getItem(RELOAD_KEY);
      if (lastReload !== null && time - Number(lastReload) < RELOAD_WINDOW_MS) return;
      // Persist the guard before navigating so it also protects the next page.
      storage.setItem(RELOAD_KEY, String(time));
    } catch {
      // A reload is unsafe if the guard cannot survive it.
      return;
    }
    reloading = true;
    reload();
  }

  function onError(event: Event) {
    const target = event.target;
    const source = target instanceof HTMLScriptElement ? target.src
      : target instanceof HTMLLinkElement && target.rel === "stylesheet" ? target.href
      : null;
    if (
      (source !== null && isNextAsset(source, page.location.origin)) ||
      (event instanceof ErrorEvent && isChunkError(event.error, page.location.origin))
    ) recover();
  }

  function onRejection(event: PromiseRejectionEvent) {
    if (isChunkError(event.reason, page.location.origin)) recover();
  }

  // Resource errors do not bubble. Observe them before the runtime handles the failure.
  page.addEventListener("error", onError, true);
  page.addEventListener("unhandledrejection", onRejection);
  return () => {
    page.removeEventListener("error", onError, true);
    page.removeEventListener("unhandledrejection", onRejection);
  };
}
