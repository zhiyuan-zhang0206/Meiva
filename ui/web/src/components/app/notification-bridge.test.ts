import { afterEach, beforeEach, expect, it, vi } from "vitest";

import fixture from "../../../../../base/api_contracts/tests/fixtures/notifications.json";
import { createHostApi } from "@/lib/transport/host/api";
import { startNotificationBridge } from "./notification-bridge";

const snapshots = new Map(fixture.snapshots.map(({ name, snapshot }) => [name, snapshot]));
const settle = async () => { await vi.advanceTimersByTimeAsync(0); };
let stop: (() => void) | undefined;
let visible = true;
let focused = true;

function setView(view: { visible: boolean; focused: boolean; search: string }) {
  const visibilityChanged = view.visible !== visible;
  const focusChanged = view.focused !== focused;
  visible = view.visible;
  focused = view.focused;
  if (visibilityChanged) document.dispatchEvent(new Event("visibilitychange"));
  if (focusChanged) window.dispatchEvent(new Event(focused ? "focus" : "blur"));
  if (window.location.search !== view.search) window.history.replaceState(null, "", `/${view.search}`);
}

async function mount(readSnapshot: () => Promise<unknown>, pending?: unknown) {
  const fetch = vi.fn(async () => new Response(JSON.stringify(await readSnapshot())))
    .mockResolvedValueOnce(new Response(JSON.stringify({ authenticated: true })));
  const api = createHostApi({ fetch }, vi.fn(), () => "https://console.example");
  await api.checkAuth();
  const invoke = vi.fn((command: string, _args?: unknown) => {
    if (command !== "app_take_pending_click") return Promise.resolve(null);
    const click = pending;
    pending = undefined;
    return Promise.resolve(click);
  });
  let changed: () => void = () => undefined;
  stop = startNotificationBridge(invoke, api.notificationSnapshot, () => ({
    visible, focused, search: window.location.search,
  }), vi.fn(), (listener) => {
    changed = listener;
    return () => { changed = () => undefined; };
  });
  return {
    /** A Host says its notifications differ. */
    changed: () => changed(),
    calls: () => invoke.mock.calls.filter(([command]) => command === "app_notify").map(([, args]) => args),
    click: (value: unknown) => { pending = value; },
  };
}

beforeEach(() => {
  vi.useFakeTimers();
  setView({ visible: true, focused: true, search: "" });
});

afterEach(() => {
  stop?.();
  stop = undefined;
  vi.restoreAllMocks();
  vi.useRealTimers();
});

it.each(fixture.reconciliation)("renders $name", async ({ initial, events, expected_calls }) => {
  setView(initial);
  let snapshot = snapshots.get(events[0].snapshot ?? "");
  const bridge = await mount(() => Promise.resolve(snapshot));
  await settle();
  for (const event of events.slice(1)) {
    if (event.type === "state" && event.search !== undefined) {
      setView(event);
    } else {
      snapshot = snapshots.get(event.snapshot ?? "");
      bridge.changed();
    }
    await settle();
  }
  expect(bridge.calls()).toEqual(expected_calls);
});

it.each(fixture.pending_clicks)("opens $name while the first snapshot is unavailable", async ({ pending, expected_path }) => {
  await mount(() => Promise.reject(new Error("snapshot unavailable")), pending);
  await settle();
  expect(window.location.pathname + window.location.search).toBe(expected_path);
});

it("handles a warm tap even while a previous read is stalled", async () => {
  const { pending, expected_path } = fixture.pending_clicks[0];
  const read = vi.fn(() => new Promise(() => undefined));
  const bridge = await mount(read);
  await settle();
  bridge.click(pending);
  window.dispatchEvent(new Event("meiva-notification-tap"));
  await settle();
  expect(window.location.pathname + window.location.search).toBe(expected_path);
  expect(read).toHaveBeenCalledOnce();
});

it("uses the production validator and leaves the presented set intact on malformed or failed snapshots", async () => {
  const read = vi.fn<() => Promise<unknown>>()
    .mockResolvedValueOnce(snapshots.get("both_kinds"));
  for (const row of fixture.invalid_snapshots.filter(({ schema_rejects }) => schema_rejects)) {
    read.mockResolvedValueOnce(row.snapshot);
  }
  read.mockRejectedValueOnce(new Error("offline"));
  read.mockResolvedValue(snapshots.get("empty"));
  const bridge = await mount(read);
  await settle();
  const initialCalls = bridge.calls();
  expect(initialCalls).toHaveLength(2);
  // One change is told; each failed read is then repeated until one succeeds.
  bridge.changed();
  for (const _ of fixture.invalid_snapshots.filter(({ schema_rejects }) => schema_rejects)) {
    await vi.advanceTimersByTimeAsync(15_000);
    expect(bridge.calls()).toEqual(initialCalls);
  }
  await vi.advanceTimersByTimeAsync(15_000);
  expect(bridge.calls()).toEqual(
    fixture.reconciliation.find(({ name }) => name === "empty_snapshot_retracts_every_presented_notification")?.expected_calls,
  );
});

it("reads notification snapshots through the signed browser transport and rejects error responses", async () => {
  const origin = "https://console.example";
  const fetch = vi.fn()
    .mockResolvedValueOnce(new Response(JSON.stringify({ authenticated: true })))
    .mockResolvedValueOnce(new Response(JSON.stringify(snapshots.get("empty"))))
    .mockResolvedValueOnce(new Response(JSON.stringify(snapshots.get("empty")), { status: 405 }));
  const api = createHostApi({ fetch }, vi.fn(), () => origin);
  await api.checkAuth();
  const controller = new AbortController();
  const signal = controller.signal;
  await expect(api.notificationSnapshot(signal)).resolves.toEqual(snapshots.get("empty"));
  expect(fetch).toHaveBeenLastCalledWith("/api/notifications", expect.objectContaining({
    method: "GET", credentials: "same-origin", mode: "same-origin", cache: "no-store",
    redirect: "error", signal: expect.any(AbortSignal) as AbortSignal,
    headers: { "X-Meiva-Browser-Origin": origin },
  }));
  const sentInit = fetch.mock.calls.at(-1)?.[1] as RequestInit | undefined;
  expect(sentInit?.signal?.aborted).toBe(false);
  controller.abort(new DOMException("Cancelled", "AbortError"));
  expect(sentInit?.signal?.aborted).toBe(true);
  await expect(api.notificationSnapshot(new AbortController().signal)).rejects.toMatchObject({ status: 405 });
});
