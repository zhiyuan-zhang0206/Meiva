// meiva:note
// The browser port a test hands in: a page whose address, storage, media answers, clipboard,
// beacon and scrolling are values the test sets, with a record of what the component asked for.
//
// By default the fake is the page the test itself runs in — its address, its two storage areas and
// its media queries — so a test that sets `window.innerWidth` or seeds `localStorage` keeps the
// meaning it had before the port existed, while a test that wants a specific answer passes one
// (`{ media: { "(pointer: coarse)": true } }`) instead of stubbing a global. What is new is the
// record: `browser.actions` says what the component asked the page to do.
//
// It resolves a relative address against the page the test is on, and it can refuse a whole area
// (`refuseStorage`) or one operation while reads still work (`failStorage`), so the `unavailable`
// answer is constructed rather than assumed.
//
// It lives beside the port because the hooks in lib/ are the first thing a test drives through it,
// and lib/ may not import src/test-support/ (that would close a cycle: test-support already
// reaches lib). `src/test-support/browser.ts` re-exports it for component tests.
// meiva:link ui/web/src/docs/frontend-state/browser-port.md

import { createElement, type ReactNode } from "react";

import type {
  Browser,
  MediaQuery,
  PageLocation,
  StorageRead,
  ViewportCause,
  ViewportReading,
} from "./browser";
import { pageLocation } from "./browser";
import { BrowserProvider } from "./browser-provider";

export interface FakeActions {
  readonly assigned: string[];
  readonly createdUrls: string[];
  readonly revokedUrls: string[];
  readonly pushed: { readonly url: string; readonly state: unknown }[];
  readonly replaced: { readonly url: string; readonly state: unknown }[];
  readonly scrolled: { readonly target: Element; readonly block: ScrollLogicalPosition }[];
  readonly highlighted: { readonly target: HTMLElement; readonly ranges?: readonly Range[] }[];
  readonly copied: string[];
  readonly beaconed: { readonly url: string; readonly body: string }[];
  // meiva:note
  // Every message the component put in front of the reader, in order.
  readonly confirmed: string[];
  traversals: number;
  backs: number;
  viewportScrollResets: number;
  viewportScaleResets: number;
}

export interface FakeStore {
  get(key: string): string | undefined;
  has(key: string): boolean;
}

// meiva:note
// One element the fake watches: `fire` is what a browser reports when the element's box changes,
// and `released` says whether the caller ended the watch.
export interface FakeSizeWatch {
  readonly target: Element;
  readonly released: boolean;
  fire(): void;
}

// meiva:note
// One idle slice the fake was asked for: `fire` runs the work a real idle callback would run,
// `cancelled` says whether the caller dropped it first, and `ran` whether the work happened.
export interface FakeIdleRequest {
  readonly ran: boolean;
  readonly cancelled: boolean;
  fire(): void;
}

export interface FakeBrowser extends Browser {
  href(): string;
  moveTo(href: string, state?: unknown): void;
  traverse(href: string, state?: unknown): void;
  back(): void;
  forward(): void;
  answerMedia(query: string, matches: boolean): void;
  // meiva:note
  // Answer the next viewport read, and tell whoever subscribed that it moved.
  answerViewport(reading: ViewportReading): void;
  rotateViewport(reading?: ViewportReading): void;
  recheckViewport(reading?: ViewportReading): void;
  rotationRecheckViewport(reading?: ViewportReading): void;
  refuseStorage(refused: boolean): void;
  failStorage(area: "local" | "session", operations: "write" | "remove" | "both"): void;
  clipboardAccepts(accepts: boolean): void;
  // meiva:note
  // What the reader answers the next `dialogs.confirm`; `true` unless a case says otherwise.
  answerConfirm(accepts: boolean): void;
  beaconAccepts(accepts: boolean): void;
  readonly localValues: FakeStore;
  readonly sessionValues: FakeStore;
  readonly actions: FakeActions;
  // meiva:note
  // Every element a caller asked to watch, in order; `fire` reports a size change and `released`
  // says the watch ended.
  readonly sizeWatches: FakeSizeWatch[];
  // meiva:note
  // Every idle slice asked for in `idle: "manual"` mode, in order.
  readonly idleRequests: FakeIdleRequest[];
}

export interface FakeBrowserOptions {
  readonly href?: string;
  readonly viewport?: ViewportReading;
  readonly local?: Readonly<Record<string, string>>;
  readonly session?: Readonly<Record<string, string>>;
  readonly media?: Readonly<Record<string, boolean>>;
  // meiva:note
  // How the fake answers an idle request. `live` (the default) schedules on the page the test runs
  // in, so a suite that does not care keeps the meaning it had; `manual` records the request for
  // the test to fire; `immediate` runs the work at once, for a page whose deferred subtrees must
  // mount in the same commit.
  readonly idle?: "live" | "manual" | "immediate";
  readonly fetch?: (url: string, init?: RequestInit) => Promise<Response>;
}

interface Backing {
  get(key: string): string | null;
  set(key: string, value: string): void;
  remove(key: string): void;
}

function memoryBacking(seed: Readonly<Record<string, string>>): Backing {
  const values = new Map(Object.entries(seed));
  return {
    get: (key) => values.get(key) ?? null,
    set: (key, value) => void values.set(key, value),
    remove: (key) => void values.delete(key),
  };
}

function liveStorage(area: "localStorage" | "sessionStorage"): Backing | null {
  if (typeof window === "undefined") return null;
  try {
    const storage = window[area];
    return {
      get: (key) => storage.getItem(key),
      set: (key, value) => storage.setItem(key, value),
      remove: (key) => storage.removeItem(key),
    };
  } catch {
    return null;
  }
}

function view(backing: Backing | null): FakeStore {
  return {
    get: (key) => backing?.get(key) ?? undefined,
    has: (key) => backing?.get(key) != null,
  };
}

export function pageWrapper(browser: FakeBrowser) {
  return function Page({ children }: { children: ReactNode }) {
    return createElement(BrowserProvider, { browser }, children);
  };
}

export function fakeBrowser(options: FakeBrowserOptions = {}): FakeBrowser {
  const live = typeof window === "undefined" ? null : window;
  // meiva:note
  // A caller may write the page it wants as a path (`/#ticket=x`); it is resolved against the
  // page the test runs on, so `pageLocation` always receives an absolute address.
  const base = live?.location.href ?? "http://fake.local/";
  let href = options.href === undefined ? base : new URL(options.href, base).href;
  let historyEntries: { href: string; state: unknown }[] = [{ href, state: null }];
  let historyIndex = 0;
  const cloneState = (value: unknown): unknown => (value === undefined ? null : structuredClone(value));
  const currentEntry = () => historyEntries[historyIndex] ?? { href, state: null };
  let refused = false;
  let acceptsClipboard = true;
  let acceptsConfirm = true;
  let acceptsBeacon = true;
  const localValues =
    options.local === undefined ? liveStorage("localStorage") : memoryBacking(options.local);
  const sessionValues =
    options.session === undefined ? liveStorage("sessionStorage") : memoryBacking(options.session);
  const answers = new Map<
    string,
    { matches: boolean; explicit: boolean; listeners: Set<() => void> }
  >(
    Object.entries(options.media ?? {}).map(([query, matches]) => [
      query,
      { matches, explicit: true, listeners: new Set() },
    ]),
  );
  const traverseListeners = new Set<() => void>();
  const viewportListeners = new Set<(cause: ViewportCause) => void>();
  const tellViewport = (cause: ViewportCause) => {
    for (const listener of [...viewportListeners]) listener(cause);
  };
  const sizeWatches: FakeSizeWatch[] = [];
  const idleRequests: FakeIdleRequest[] = [];
  const idleMode = options.idle ?? "live";
  // meiva:note
  // Without an answer the fake is the page the test runs in, the same rule its storage and media
  // follow: a suite that does not care about the viewport keeps the meaning it had.
  const liveVisual = live?.visualViewport ?? null;
  let viewportReading: ViewportReading =
    options.viewport ??
    (liveVisual === null ||
    typeof liveVisual.height !== "number" ||
    typeof liveVisual.scale !== "number"
      ? { layoutHeight: live?.innerHeight ?? 0, visual: null }
      : {
          layoutHeight: live?.innerHeight ?? 0,
          visual: { height: liveVisual.height, scale: liveVisual.scale },
        });
  const resolve = (url: string): string => new URL(url, href).href;
  const actions: FakeActions = {
    assigned: [],
    createdUrls: [],
    revokedUrls: [],
    pushed: [],
    replaced: [],
    scrolled: [],
    highlighted: [],
    copied: [],
    beaconed: [],
    confirmed: [],
    traversals: 0,
    backs: 0,
    viewportScrollResets: 0,
    viewportScaleResets: 0,
  };

  const failures = { local: { write: false, remove: false }, session: { write: false, remove: false } };

  const area = (name: "local" | "session", backing: Backing | null) => ({
    read(key: string): StorageRead {
      if (refused || backing === null) return { state: "unavailable" };
      try {
        const value = backing.get(key);
        return value === null ? { state: "absent" } : { state: "found", value };
      } catch {
        return { state: "unavailable" };
      }
    },
    write(key: string, value: string): "stored" | "unavailable" {
      if (refused || backing === null || failures[name].write) return "unavailable";
      try {
        backing.set(key, value);
        return "stored";
      } catch {
        return "unavailable";
      }
    },
    remove(key: string): "removed" | "unavailable" {
      if (refused || backing === null || failures[name].remove) return "unavailable";
      try {
        backing.remove(key);
        return "removed";
      } catch {
        return "unavailable";
      }
    },
  });

  const answer = (query: string) => {
    const known = answers.get(query);
    if (known !== undefined) return known;
    const heard = { matches: false, explicit: false, listeners: new Set<() => void>() };
    answers.set(query, heard);
    return heard;
  };

  const fake: FakeBrowser = {
    selection: { read: () => null, clear: () => undefined, subscribe: () => () => undefined },
    navigation: {
      location: (): PageLocation => pageLocation(currentEntry().href),
      state: () => cloneState(currentEntry().state),
      assign(url) {
        actions.assigned.push(url);
        href = resolve(url);
        historyEntries = [{ href, state: null }];
        historyIndex = 0;
      },
      push(url, state) {
        actions.pushed.push({ url, state });
        href = resolve(url);
        historyEntries = [...historyEntries.slice(0, historyIndex + 1), { href, state: cloneState(state) }];
        historyIndex = historyEntries.length - 1;
      },
      replace(url, state) {
        actions.replaced.push({ url, state });
        href = resolve(url);
        historyEntries[historyIndex] = { href, state: cloneState(state) };
      },
      back() {
        actions.backs += 1;
      },
      onTraverse(listener) {
        traverseListeners.add(listener);
        actions.traversals = traverseListeners.size;
        return () => {
          traverseListeners.delete(listener);
          actions.traversals = traverseListeners.size;
        };
      },
    },
    local: area("local", localValues),
    session: area("session", sessionValues),
    media: {
      query(query: string): MediaQuery {
        const heard = answer(query);
        const list = live?.matchMedia(query);
        return {
          matches: () => (heard.explicit ? heard.matches : list?.matches === true),
          subscribe: (onChange) => {
            heard.listeners.add(onChange);
            list?.addEventListener("change", onChange);
            return () => {
              heard.listeners.delete(onChange);
              list?.removeEventListener("change", onChange);
            };
          },
        };
      },
    },
    clipboard: {
      write(text) {
        if (!acceptsClipboard) return Promise.resolve(false);
        actions.copied.push(text);
        return Promise.resolve(true);
      },
    },
    dialogs: {
      confirm(message) {
        actions.confirmed.push(message);
        return acceptsConfirm;
      },
    },
    beacon: {
      send(url, body) {
        if (!acceptsBeacon) return false;
        actions.beaconed.push({ url, body });
        return true;
      },
    },
    view: {
      highlight(target, ranges) {
        actions.highlighted.push({ target, ranges });
        return () => undefined;
      },
      scrollIntoView(target, block) {
        actions.scrolled.push({ target, block });
      },
    },
    viewport: {
      read: () => viewportReading,
      resetScroll() {
        actions.viewportScrollResets += 1;
      },
      resetScale() {
        actions.viewportScaleResets += 1;
      },
      subscribe(onChange) {
        viewportListeners.add(onChange);
        return () => {
          viewportListeners.delete(onChange);
        };
      },
    },
    // meiva:note
    // A watched element, reported on demand: the fake has no layout engine, so the test is the one
    // that says the box changed, and the record shows whether the caller still listens.
    size: {
      observe(target, onChange) {
        let released = false;
        const watch: FakeSizeWatch = {
          target,
          get released() {
            return released;
          },
          fire: () => {
            if (!released) onChange();
          },
        };
        sizeWatches.push(watch);
        return () => {
          released = true;
        };
      },
    },
    // meiva:note
    // An idle slice, by the mode the test chose; `live` follows the page the test runs in, so a
    // suite that moves timers keeps the meaning it had before the port.
    idle: {
      schedule(work, timing) {
        switch (idleMode) {
          case "immediate":
            work();
            return () => undefined;
          case "manual": {
            let ran = false;
            let cancelled = false;
            const request: FakeIdleRequest = {
              get ran() {
                return ran;
              },
              get cancelled() {
                return cancelled;
              },
              fire: () => {
                if (ran || cancelled) return;
                ran = true;
                work();
              },
            };
            idleRequests.push(request);
            return () => {
              cancelled = true;
            };
          }
          case "live": {
            if (live !== null && typeof live.requestIdleCallback === "function") {
              const handle = live.requestIdleCallback(work, { timeout: timing.deadlineMs });
              return () => live.cancelIdleCallback(handle);
            }
            const timer = setTimeout(work, timing.fallbackDelayMs);
            return () => clearTimeout(timer);
          }
        }
      },
    },
    // meiva:note
    // Object URLs the fake hands out carry the same prefix a real page's do, so an assertion reads
    // like the value the DOM shows, and every create/revoke is recorded in `actions` — a preview
    // that is never revoked shows up as a created URL with no matching revoke.
    objectUrls: {
      create() {
        const url = `blob:meiva-${actions.createdUrls.length + 1}`;
        actions.createdUrls.push(url);
        return url;
      },
      revoke(url) {
        actions.revokedUrls.push(url);
      },
    },
    fetch:
      options.fetch ??
      ((url) => Promise.reject(new Error(`unanswered browser.fetch in test: ${url}`))),
    href: () => currentEntry().href,
    moveTo(next, state) {
      href = resolve(next);
      historyEntries[historyIndex] = {
        href,
        state: state === undefined ? currentEntry().state : cloneState(state),
      };
    },
    traverse(next, state) {
      href = resolve(next);
      historyEntries[historyIndex] = { href, state: cloneState(state) };
      for (const listener of [...traverseListeners]) listener();
    },
    back() {
      if (historyIndex === 0) return;
      historyIndex -= 1;
      href = currentEntry().href;
      for (const listener of [...traverseListeners]) listener();
    },
    forward() {
      if (historyIndex >= historyEntries.length - 1) return;
      historyIndex += 1;
      href = currentEntry().href;
      for (const listener of [...traverseListeners]) listener();
    },
    answerViewport(reading) {
      viewportReading = reading;
      tellViewport("moved");
    },
    rotateViewport(reading) {
      if (reading !== undefined) viewportReading = reading;
      tellViewport("rotated");
    },
    recheckViewport(reading) {
      if (reading !== undefined) viewportReading = reading;
      tellViewport("recheck");
    },
    rotationRecheckViewport(reading) {
      if (reading !== undefined) viewportReading = reading;
      tellViewport("rotation-recheck");
    },
    answerMedia(query, matches) {
      const heard = answer(query);
      heard.matches = matches;
      heard.explicit = true;
      for (const listener of [...heard.listeners]) listener();
    },
    refuseStorage(value) {
      refused = value;
    },
    failStorage(areaName, operations) {
      failures[areaName].write = operations === "write" || operations === "both";
      failures[areaName].remove = operations === "remove" || operations === "both";
    },
    clipboardAccepts(value) {
      acceptsClipboard = value;
    },
    answerConfirm(value) {
      acceptsConfirm = value;
    },
    beaconAccepts(value) {
      acceptsBeacon = value;
    },
    localValues: view(localValues),
    sessionValues: view(sessionValues),
    actions,
    sizeWatches,
    idleRequests,
  };
  return fake;
}
