import { isAgentUuid, type NotificationWire } from "@/lib/contracts/types";
import { validateNotificationSnapshot } from "@/lib/transport/host/wire-validators-generated.cjs";

type Invoke = (command: string, args?: unknown) => Promise<unknown>;
type ReadSnapshot = (signal: AbortSignal) => Promise<unknown>;

const POLL_MS = 15_000;
const FETCH_TIMEOUT_MS = 5_000;

function openAgentAddress(): string | null {
  if (document.visibilityState !== "visible" || !document.hasFocus()) return null;
  const addresses = new URLSearchParams(window.location.search).getAll("agent_id");
  if (addresses.length !== 1) return null;
  const address = addresses[0];
  const alias = Number(address);
  return isAgentUuid(address) || (Number.isSafeInteger(alias) && alias > 0 && String(alias) === address)
    ? address : null;
}

function clickedAgent(value: unknown): string | null {
  if (typeof value !== "object" || value === null || Object.keys(value).length !== 2 ||
      !("agent" in value) || !isAgentUuid(value.agent) ||
      !("tag" in value) || typeof value.tag !== "string" || value.tag.length === 0) return null;
  return value.agent;
}

export function startNotificationBridge(invoke: Invoke, readSnapshot: ReadSnapshot): () => void {
  const stop = new AbortController();
  const presented = new Map<string, NotificationWire>();
  let latest: readonly NotificationWire[] | undefined;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let polling = false;
  let checkingClick = false;

  function notify(mode: "alert" | "replace" | "retract", item: NotificationWire) {
    const { tag, agent, subject, body } = item;
    void invoke("app_notify", {
      mode, tag, agent, title: mode === "retract" ? "" : subject,
      body: mode === "retract" ? "" : body ?? "",
    }).catch((error: unknown) => console.error("[meiva-app] notification failed", error));
  }

  function reconcile() {
    if (latest === undefined) return;
    const open = openAgentAddress();
    const current = new Map(latest.filter(({ kind, agent, alias }) =>
      kind !== "unread" || (open !== agent && (alias === null || open !== String(alias)))
    ).map((item) => [item.tag, item]));
    for (const [tag, item] of presented) {
      if (!current.has(tag)) {
        presented.delete(tag);
        notify("retract", item);
      }
    }
    for (const [tag, item] of current) {
      const shown = presented.get(tag);
      presented.set(tag, item);
      if (!shown) notify("alert", item);
      else if (shown.subject !== item.subject || shown.body !== item.body) notify("replace", item);
    }
  }

  async function checkClick() {
    if (checkingClick) return;
    checkingClick = true;
    try {
      const agent = clickedAgent(await invoke("app_take_pending_click"));
      if (agent !== null && !stop.signal.aborted) {
        window.history.pushState(null, "", `/?agent_id=${encodeURIComponent(agent)}`);
        window.dispatchEvent(new PopStateEvent("popstate"));
      }
    } catch (error) {
      console.error("[meiva-app] notification click check failed", error);
    } finally {
      checkingClick = false;
    }
  }

  async function poll() {
    if (polling) return;
    polling = true;
    clearTimeout(timer);
    try {
      const signal = AbortSignal.any([stop.signal, AbortSignal.timeout(FETCH_TIMEOUT_MS)]);
      const value = await readSnapshot(signal);
      signal.throwIfAborted();
      if (!validateNotificationSnapshot(value)) throw new Error("Invalid notification snapshot.");
      latest = value.notifications;
      reconcile();
    } catch (error) {
      latest = undefined;
      if (!stop.signal.aborted) console.error("[meiva-app] notification snapshot poll failed", error);
    } finally {
      polling = false;
      if (!stop.signal.aborted) timer = setTimeout(wake, POLL_MS);
    }
  }

  function onTap() {
    void checkClick();
  }

  function wake() {
    void checkClick();
    void poll();
  }

  function visibility() {
    if (document.visibilityState === "visible") wake();
    else reconcile();
  }

  const pushState = window.history.pushState.bind(window.history);
  const replaceState = window.history.replaceState.bind(window.history);
  const push: History["pushState"] = (...args) => {
    pushState(...args);
    reconcile();
  };
  const replace: History["replaceState"] = (...args) => {
    replaceState(...args);
    reconcile();
  };
  window.history.pushState = push;
  window.history.replaceState = replace;
  window.addEventListener("meiva-notification-tap", onTap);
  window.addEventListener("focus", wake);
  window.addEventListener("online", wake);
  window.addEventListener("blur", reconcile);
  window.addEventListener("popstate", reconcile);
  window.addEventListener("hashchange", reconcile);
  document.addEventListener("visibilitychange", visibility);
  wake();

  return () => {
    stop.abort();
    clearTimeout(timer);
    if (window.history.pushState === push) window.history.pushState = pushState;
    if (window.history.replaceState === replace) window.history.replaceState = replaceState;
    window.removeEventListener("meiva-notification-tap", onTap);
    window.removeEventListener("focus", wake);
    window.removeEventListener("online", wake);
    window.removeEventListener("blur", reconcile);
    window.removeEventListener("popstate", reconcile);
    window.removeEventListener("hashchange", reconcile);
    document.removeEventListener("visibilitychange", visibility);
  };
}
