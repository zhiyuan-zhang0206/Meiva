// meiva:note
// The real implementation, driven by a page object a test builds: every branch — a browser that
// refuses storage, a page without the async clipboard, a frame with no page at all — is a value
// here, so nothing stubs a global.
// meiva:link ui/web/src/docs/frontend-state/browser-port.md

import { describe, expect, it } from "vitest";

import type { ViewportCause } from "./browser";
import type {
  LiveDocument,
  LiveNavigator,
  LivePage,
  LivePageEventType,
  LiveViewport,
} from "./system-browser";
import {
  browserOver,
  clipboardOver,
  dialogsOver,
  idleOver,
  mediaOver,
  navigationOver,
  storageOver,
  viewportOver,
} from "./system-browser";

function warnings(): string[] {
  return [];
}

function storageOf(entries: Record<string, string> = {}): Storage {
  const values = new Map(Object.entries(entries));
  return {
    get length() {
      return values.size;
    },
    clear: () => values.clear(),
    getItem: (key: string) => values.get(key) ?? null,
    key: (index: number) => [...values.keys()][index] ?? null,
    removeItem: (key: string) => void values.delete(key),
    setItem: (key: string, value: string) => void values.set(key, value),
  };
}

function navigatorOf(overrides: Partial<LiveNavigator> = {}): LiveNavigator {
  return {
    clipboard: { writeText: () => Promise.resolve() },
    sendBeacon: () => true,
    ...overrides,
  };
}

function documentOf(overrides: Partial<LiveDocument> = {}): LiveDocument {
  const box = {
    value: "",
    style: {} as CSSStyleDeclaration,
    select: () => undefined,
  } as unknown as HTMLTextAreaElement;
  return {
    createElement: () => box,
    body: { appendChild: () => undefined, removeChild: () => undefined },
    execCommand: () => true,
    ...overrides,
  };
}

// meiva:note
// A viewport a test can move: `height` is writable here (the port's reading is a snapshot, so the
// real interface has it read-only), and `fire` tells every subscriber what a browser would.
interface ViewportDouble extends LiveViewport {
  height: number;
  fire(): void;
  listening(): number;
}

function viewportOf(height: number, scale = 1): ViewportDouble {
  const listeners: Record<"resize" | "scroll", Set<() => void>> = {
    resize: new Set(),
    scroll: new Set(),
  };
  return {
    height,
    scale,
    addEventListener: (type, listener) => void listeners[type].add(listener),
    removeEventListener: (type, listener) => void listeners[type].delete(listener),
    fire: () => {
      for (const set of [listeners.resize, listeners.scroll]) for (const listener of [...set]) listener();
    },
    listening: () => listeners.resize.size + listeners.scroll.size,
  };
}

function pageOf(overrides: Partial<LivePage> = {}): LivePage {
  const listeners = new Set<() => void>();
  const page: LivePage = {
    location: { href: "http://gateway.test/shell/7#inbox", assign: () => undefined },
    history: {
      state: null,
      pushState: () => undefined,
      replaceState: () => undefined,
      back: () => undefined,
    },
    addEventListener: (_type, listener) => void listeners.add(listener),
    removeEventListener: (_type, listener) => void listeners.delete(listener),
    localStorage: () => storageOf(),
    createObjectUrl: () => "blob:page",
    revokeObjectUrl: () => undefined,
    fetch: () => Promise.reject(new Error("unused fetch in pageOf")),
    sessionStorage: () => storageOf(),
    matchMedia: (query) => ({
      matches: query === "(min-width: 768px)",
      addEventListener: () => undefined,
      removeEventListener: () => undefined,
    }) as unknown as MediaQueryList,
    innerHeight: 900,
    visualViewport: viewportOf(900),
    viewportMeta: () => null,
    scrollTo: () => undefined,
    navigator: navigatorOf(),
    document: documentOf(),
    confirm: () => true,
    setTimeout: () => 0,
    clearTimeout: () => undefined,
  };
  return Object.assign(page, overrides);
}

describe("storageOver", () => {
  it("writes and removes through the area", () => {
    const backing = storageOf();
    const storage = storageOver(() => backing, "local", warnings().push);
    expect(storage.write("meiva.tab", "inbox")).toBe("stored");
    expect(backing.getItem("meiva.tab")).toBe("inbox");
    expect(storage.remove("meiva.tab")).toBe("removed");
    expect(backing.getItem("meiva.tab")).toBeNull();
  });

  it("answers unavailable and warns once when the browser refuses storage", () => {
    const said: string[] = [];
    const storage = storageOver(
      () => {
        throw new Error("blocked by the browser");
      },
      "local",
      (message) => said.push(message),
    );
    expect(storage.read("a")).toEqual({ state: "unavailable" });
    expect(storage.write("a", "1")).toBe("unavailable");
    expect(storage.remove("a")).toBe("unavailable");
    expect(said).toHaveLength(1);
    expect(said[0]).toContain("local storage is unavailable");
  });

});

describe("mediaOver", () => {
  it("answers a query and follows its changes", () => {
    const listeners = new Set<() => void>();
    let matches = true;
    const media = mediaOver(
      () =>
        ({
          get matches() {
            return matches;
          },
          addEventListener: (_type: string, listener: () => void) => void listeners.add(listener),
          removeEventListener: (_type: string, listener: () => void) => void listeners.delete(listener),
        }) as unknown as MediaQueryList,
    );
    const query = media.query("(min-width: 768px)");
    expect(query.matches()).toBe(true);
    let changes = 0;
    const stop = query.subscribe(() => {
      changes += 1;
    });
    expect(listeners.size).toBe(1);
    matches = false;
    for (const listener of listeners) listener();
    expect(query.matches()).toBe(false);
    expect(changes).toBe(1);
    stop();
    expect(listeners.size).toBe(0);
  });

});

describe("navigationOver", () => {
  it("reads the address and the entry's state", () => {
    const navigation = navigationOver(pageOf({ history: { ...pageOf().history, state: { a: 1 } } }));
    expect(navigation.location()).toEqual({
      href: "http://gateway.test/shell/7#inbox",
      pathname: "/shell/7",
      search: "",
      hash: "#inbox",
    });
    expect(navigation.state()).toEqual({ a: 1 });
  });

  it("delivers a traversal to its listener until it is released", () => {
    const listeners = new Set<() => void>();
    const navigation = navigationOver(
      pageOf({
        addEventListener: (_type, listener) => void listeners.add(listener),
        removeEventListener: (_type, listener) => void listeners.delete(listener),
      }),
    );
    let traversed = 0;
    const stop = navigation.onTraverse(() => {
      traversed += 1;
    });
    for (const listener of listeners) listener();
    expect(traversed).toBe(1);
    stop();
    expect(listeners.size).toBe(0);
  });

});

describe("clipboardOver", () => {
  it("falls back to execCommand when the page has no async clipboard", async () => {
    const executed: string[] = [];
    const clipboard = clipboardOver(
      navigatorOf({ clipboard: undefined }),
      documentOf({ execCommand: (command) => (void executed.push(command), true) }),
    );
    await expect(clipboard.write("hello")).resolves.toBe(true);
    expect(executed).toEqual(["copy"]);
  });

  it("reports a copy the page refused rather than throwing", async () => {
    const clipboard = clipboardOver(
      navigatorOf({ clipboard: { writeText: () => Promise.reject(new Error("denied")) } }),
      documentOf(),
    );
    await expect(clipboard.write("hello")).resolves.toBe(false);
  });

});

describe("viewportOver", () => {
  it("reads the layout height and the visual band each time it is asked", () => {
    const visual = viewportOf(640, 1);
    let innerHeight = 900;
    const page = pageOf({ visualViewport: visual });
    Object.defineProperty(page, "innerHeight", { get: () => innerHeight });
    const viewport = viewportOver(page);
    expect(viewport.read()).toEqual({ layoutHeight: 900, visual: { height: 640, scale: 1 } });
    innerHeight = 1080;
    visual.height = 900;
    expect(viewport.read()).toEqual({ layoutHeight: 1080, visual: { height: 900, scale: 1 } });
  });

  it("follows the visual viewport's and page's resize and scroll, and stops on unsubscribe", () => {
    const visual = viewportOf(640);
    const pageEvents: Record<LivePageEventType, Set<() => void>> = {
      popstate: new Set(),
      resize: new Set(),
      scroll: new Set(),
      orientationchange: new Set(),
    };
    const documentEvents = new Set<() => void>();
    const viewport = viewportOver(
      pageOf({
        document: documentOf({
          addEventListener: (type, listener) => {
            if (type === "visibilitychange") documentEvents.add(listener);
          },
          removeEventListener: (type, listener) => {
            if (type === "visibilitychange") documentEvents.delete(listener);
          },
        }),
        visualViewport: visual,
        addEventListener: (type, listener) => void pageEvents[type].add(listener),
        removeEventListener: (type, listener) => void pageEvents[type].delete(listener),
      }),
    );
    let heard = 0;
    const unsubscribe = viewport.subscribe(() => {
      heard += 1;
    });
    expect(visual.listening()).toBe(2);
    expect(pageEvents.resize.size).toBe(1);
    expect(pageEvents.scroll.size).toBe(1);
    expect(pageEvents.orientationchange.size).toBe(1);
    expect(documentEvents.size).toBe(1);
    visual.fire();
    expect(heard).toBe(2);
    for (const listener of [...pageEvents.resize, ...pageEvents.scroll]) listener();
    expect(heard).toBe(4);

    unsubscribe();
    expect(visual.listening()).toBe(0);
    expect(pageEvents.resize.size).toBe(0);
    expect(pageEvents.scroll.size).toBe(0);
    expect(pageEvents.orientationchange.size).toBe(0);
    expect(documentEvents.size).toBe(0);
    visual.fire();
    expect(heard).toBe(4);
  });

});

function rotatingPage(content: string | null = "width=device-width, initial-scale=1, viewport-fit=cover") {
  const pageEvents: Record<LivePageEventType, Set<() => void>> = {
    popstate: new Set(),
    resize: new Set(),
    scroll: new Set(),
    orientationchange: new Set(),
  };
  const documentEvents = { visibilitychange: new Set<() => void>() };
  const orientation = new Set<() => void>();
  const portrait = new Set<() => void>();
  const meta = content === null ? null : { content };
  const writes: string[] = [];
  const metaView = meta === null ? null : {
    get content() {
      return meta.content;
    },
    set content(next: string) {
      writes.push(next);
      meta.content = next;
    },
  };
  const scrolls: [number, number][] = [];
  const pending = new Map<number, { at: number; work: () => void }>();
  let now = 0;
  let nextTimer = 1;
  const state = { visibility: "visible", portrait: true };
  const document = documentOf({
    addEventListener: (type, listener) => {
      if (type === "visibilitychange") documentEvents.visibilitychange.add(listener);
    },
    removeEventListener: (type, listener) => {
      if (type === "visibilitychange") documentEvents.visibilitychange.delete(listener);
    },
  });
  Object.defineProperty(document, "visibilityState", { get: () => state.visibility });
  const page = pageOf({
    visualViewport: viewportOf(820),
    addEventListener: (type, listener) => void pageEvents[type].add(listener),
    removeEventListener: (type, listener) => void pageEvents[type].delete(listener),
    screenOrientation: {
      addEventListener: (_type, listener) => void orientation.add(listener),
      removeEventListener: (_type, listener) => void orientation.delete(listener),
    },
    matchMedia: (query) =>
      ({
        get matches() {
          return query === "(orientation: portrait)" && state.portrait;
        },
        addEventListener: (_type: string, listener: () => void) => void portrait.add(listener),
        removeEventListener: (_type: string, listener: () => void) => void portrait.delete(listener),
      }) as unknown as MediaQueryList,
    viewportMeta: () => metaView,
    scrollTo: (x, y) => void scrolls.push([x, y]),
    document,
    setTimeout: (work, delayMs) => {
      const handle = nextTimer++;
      pending.set(handle, { at: now + delayMs, work });
      return handle;
    },
    clearTimeout: (handle) => void pending.delete(handle),
  });
  const advance = (ms: number) => {
    const until = now + ms;
    for (;;) {
      const due = [...pending.entries()]
        .filter(([, timer]) => timer.at <= until)
        .sort((a, b) => a[1].at - b[1].at || a[0] - b[0])
        .at(0);
      if (due === undefined) break;
      pending.delete(due[0]);
      now = due[1].at;
      due[1].work();
    }
    now = until;
  };
  return {
    page,
    meta,
    writes,
    scrolls,
    advance,
    state,
    pageEvents,
    documentEvents,
    orientation,
    portrait,
    pendingTimers: () => pending.size,
    fire: (set: Set<() => void>) => {
      for (const listener of [...set]) listener();
    },
  };
}

describe("viewportOver — rotation", () => {
  function heard(rotating: ReturnType<typeof rotatingPage>) {
    const viewport = viewportOver(rotating.page);
    const causes: [number, ViewportCause][] = [];
    let clock = 0;
    const advance = (ms: number) => {
      for (let tick = 0; tick < ms; tick += 1) {
        clock += 1;
        rotating.advance(1);
      }
    };
    const unsubscribe = viewport.subscribe((cause) => void causes.push([clock, cause]));
    return { viewport, causes, advance, unsubscribe };
  }

  it("treats orientationchange, screen.orientation and the portrait media query as one rotation", () => {
    const rotating = rotatingPage();
    const { causes, advance, unsubscribe } = heard(rotating);
    expect(rotating.pageEvents.orientationchange.size).toBe(1);
    expect(rotating.orientation.size).toBe(1);
    expect(rotating.portrait.size).toBe(1);

    rotating.fire(rotating.pageEvents.orientationchange);
    rotating.fire(rotating.orientation);
    rotating.fire(rotating.portrait);
    expect(causes).toEqual([[0, "rotated"]]);
    advance(700);
    expect(causes).toEqual([
      [0, "rotated"],
      [60, "moved"],
      [180, "rotation-recheck"],
      [350, "moved"],
      [600, "moved"],
    ]);

    unsubscribe();
    expect(rotating.pageEvents.orientationchange.size).toBe(0);
    expect(rotating.orientation.size).toBe(0);
    expect(rotating.portrait.size).toBe(0);
    expect(rotating.pendingTimers()).toBe(0);
  });

  it("starts over on a second rotation after the coalescing window and drops the old samples", () => {
    const rotating = rotatingPage();
    const { causes, advance, unsubscribe } = heard(rotating);
    rotating.fire(rotating.pageEvents.orientationchange);
    advance(100);
    rotating.fire(rotating.pageEvents.orientationchange);
    advance(700);
    expect(causes.map(([, cause]) => cause)).toEqual([
      "rotated",
      "moved",
      "rotated",
      "moved",
      "rotation-recheck",
      "moved",
      "moved",
    ]);
    unsubscribe();
  });

  it("works on a page without screen.orientation or a media query list that can listen", () => {
    const rotating = rotatingPage();
    const page = Object.assign(rotating.page, {
      screenOrientation: undefined,
      matchMedia: () => ({ matches: true }) as unknown as MediaQueryList,
    });
    const causes: ViewportCause[] = [];
    const unsubscribe = viewportOver(page).subscribe((cause) => void causes.push(cause));
    rotating.fire(rotating.pageEvents.orientationchange);
    expect(causes).toEqual(["rotated"]);
    unsubscribe();
    const throwing = Object.assign(rotatingPage().page, {
      matchMedia: () => {
        throw new Error("no media");
      },
    });
    expect(() => viewportOver(throwing).subscribe(() => undefined)()).not.toThrow();
  });

  it("treats a return to the foreground in the other orientation as a rotation, and in the same one as a recheck", () => {
    const rotating = rotatingPage();
    const { causes, advance, unsubscribe } = heard(rotating);

    rotating.state.visibility = "hidden";
    rotating.fire(rotating.documentEvents.visibilitychange);
    rotating.state.portrait = false;
    rotating.state.visibility = "visible";
    rotating.fire(rotating.documentEvents.visibilitychange);
    expect(causes).toEqual([[0, "rotated"]]);
    advance(700);
    expect(causes.map(([, cause]) => cause)).toEqual([
      "rotated",
      "moved",
      "rotation-recheck",
      "moved",
      "moved",
    ]);

    causes.length = 0;
    rotating.fire(rotating.documentEvents.visibilitychange);
    expect(causes).toEqual([[700, "recheck"]]);
    unsubscribe();
  });

  it("attaches the page's listeners once for any number of subscribers", () => {
    const rotating = rotatingPage();
    const viewport = viewportOver(rotating.page);
    const first = viewport.subscribe(() => undefined);
    const second = viewport.subscribe(() => undefined);
    expect(rotating.pageEvents.orientationchange.size).toBe(1);
    first();
    expect(rotating.pageEvents.orientationchange.size).toBe(1);
    second();
    expect(rotating.pageEvents.orientationchange.size).toBe(0);
  });
});

describe("viewportOver — resetScale", () => {
  const original = "width=device-width, initial-scale=1, viewport-fit=cover";

  it("locks the viewport meta to scale 1, restores the page's own content, scrolls to the top and tells subscribers", () => {
    const rotating = rotatingPage(original);
    const viewport = viewportOver(rotating.page);
    const causes: ViewportCause[] = [];
    const unsubscribe = viewport.subscribe((cause) => void causes.push(cause));

    viewport.resetScale();
    expect(rotating.meta?.content).toBe(`${original}, minimum-scale=1, maximum-scale=1`);
    rotating.advance(59);
    expect(rotating.meta?.content).toContain("maximum-scale=1");
    expect(rotating.scrolls).toEqual([]);
    rotating.advance(1);
    expect(rotating.meta?.content).toBe(original);
    expect(rotating.scrolls).toEqual([[0, 0]]);
    expect(causes).toEqual(["moved"]);
    unsubscribe();
  });

  it("never stacks limits on rapid resets and restores the first-seen content", () => {
    const rotating = rotatingPage(`${original}, maximum-scale=5`);
    const viewport = viewportOver(rotating.page);
    const unsubscribe = viewport.subscribe(() => undefined);
    viewport.resetScale();
    rotating.advance(30);
    viewport.resetScale();
    rotating.advance(30);
    viewport.resetScale();
    expect(rotating.meta?.content).toBe(`${original}, minimum-scale=1, maximum-scale=1`);
    expect(rotating.meta?.content.match(/maximum-scale/g)).toHaveLength(1);
    rotating.advance(60);
    expect(rotating.meta?.content).toBe(`${original}, maximum-scale=5`);
    expect(rotating.pendingTimers()).toBe(0);
    unsubscribe();
  });

  it("restores the content at once when the last subscriber leaves mid-lock", () => {
    const rotating = rotatingPage(original);
    const viewport = viewportOver(rotating.page);
    const unsubscribe = viewport.subscribe(() => undefined);
    viewport.resetScale();
    unsubscribe();
    expect(rotating.meta?.content).toBe(original);
    expect(rotating.pendingTimers()).toBe(0);
  });

});

describe("browserOver", () => {
  it("builds the inert browser a server render sees", () => {
    const browser = browserOver(null, warnings().push);
    expect(browser.navigation.location()).toBeNull();
    expect(browser.local.read("a")).toEqual({ state: "unavailable" });
    expect(browser.session.write("a", "1")).toBe("unavailable");
  });
});

describe("idleOver", () => {
  it("waits the caller's delay when the page has no idle callback (Safari)", () => {
    const delays: number[] = [];
    const cleared: number[] = [];
    const idle = idleOver(
      pageOf({
        setTimeout: (_work, delayMs) => {
          delays.push(delayMs);
          return 3;
        },
        clearTimeout: (handle) => void cleared.push(handle),
      }),
    );

    const stop = idle.schedule(() => undefined, { deadlineMs: 4000, fallbackDelayMs: 2000 });

    expect(delays).toEqual([2000]);
    stop();
    expect(cleared).toEqual([3]);
  });

});

describe("dialogsOver", () => {
  it("asks the page and answers what the reader chose", () => {
    const asked: string[] = [];
    const dialogs = dialogsOver(
      pageOf({
        confirm: (message) => {
          asked.push(message);
          return false;
        },
      }),
    );

    expect(dialogs.confirm("End the session?")).toBe(false);
    expect(asked).toEqual(["End the session?"]);
  });

  it("refuses to answer for a frame with no page, rather than proceeding", () => {
    expect(() => dialogsOver(null).confirm("End the session?")).toThrow(/no one to confirm/);
  });
});
