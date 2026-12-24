import { isAgentUuid, type NotificationSnapshotWire, type NotificationWire } from "@/lib/contracts/types";

type Invoke = (command: string, args?: unknown) => Promise<unknown>;
type ReadSnapshot = (signal: AbortSignal) => Promise<NotificationSnapshotWire>;
/** Calls `changed` whenever some Host's notifications differ; returns how to stop. */
export type FollowNotifications = (changed: () => void) => () => void;
interface View {
  readonly visible: boolean;
  readonly focused: boolean;
  readonly search: string;
}

const RETRY_MS = 15_000;
const FETCH_TIMEOUT_MS = 5_000;

function openAgentAddress({ visible, focused, search }: View): string | null {
  if (!visible || !focused) return null;
  const addresses = new URLSearchParams(search).getAll("agent_id");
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

export function startNotificationBridge(
  invoke: Invoke,
  readSnapshot: ReadSnapshot,
  readView: () => View,
  reportError: (message: string, error: unknown) => void,
  follow: FollowNotifications,
): () => void {
  const stop = new AbortController();
  const presented = new Map<string, NotificationWire>();
  let latest: readonly NotificationWire[] | undefined;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let reading = false;
  const untold = { change: false };
  const changedSinceRead = () => untold.change;
  let checkingClick = false;

  function notify(mode: "alert" | "replace" | "retract", item: NotificationWire) {
    const { tag, agent, subject, body } = item;
    void invoke("app_notify", {
      mode, tag, agent, title: mode === "retract" ? "" : subject,
      body: mode === "retract" ? "" : body ?? "",
    }).catch((error: unknown) => reportError("[meiva-app] notification failed", error));
  }

  function reconcile() {
    if (latest === undefined) return;
    const open = openAgentAddress(readView());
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
      reportError("[meiva-app] notification click check failed", error);
    } finally {
      checkingClick = false;
    }
  }

  // A change told during a read may not be in it, so it is read again; only a failed read is
  // repeated on a timer.
  async function read() {
    if (reading) {
      untold.change = true;
      return;
    }
    reading = true;
    untold.change = false;
    clearTimeout(timer);
    try {
      const signal = AbortSignal.any([stop.signal, AbortSignal.timeout(FETCH_TIMEOUT_MS)]);
      const value = await readSnapshot(signal);
      signal.throwIfAborted();
      latest = value.notifications;
      reconcile();
    } catch (error) {
      latest = undefined;
      if (!stop.signal.aborted) {
        reportError("[meiva-app] notification snapshot read failed", error);
        timer = setTimeout(wake, RETRY_MS);
      }
    } finally {
      reading = false;
      if (changedSinceRead() && !stop.signal.aborted) void read();
    }
  }

  function onTap() {
    void checkClick();
  }

  function wake() {
    void checkClick();
    void read();
  }

  function visibility() {
    if (readView().visible) wake();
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
  const unfollow = follow(() => void read());
  wake();

  return () => {
    stop.abort();
    unfollow();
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
