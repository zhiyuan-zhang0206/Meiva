import { act, cleanup, render } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { BrowserProvider } from "../browser/browser-provider";
import { fakeBrowser, type FakeBrowser } from "../browser/testing";
import type { AttentionFocusIn } from "../contracts/types";
import { ATTENTION_HEARTBEAT_MS } from "../contracts/constants-generated";
import { useStore } from "../state/store";
import { transport } from "@/lib/transport/tests/fake-api";

import type { Api } from "../transport/api";
import { ApiProvider, PageProvider, WallClockProvider } from "../transport/transport-context";
import { FocusReporter } from "./focus-reporter";
import { IDLE_AFTER_MS, IDLE_CHECK_MS } from "./focus-plan";

let posts: (number | null)[];
let keepalivePosts: { agentId: number | null; keepalive?: boolean }[];
let browser: FakeBrowser;
let page: FakePage;

// meiva:note
// A page whose visibility and focus the test flips by hand.
class FakePage extends EventTarget {
  visibilityState: DocumentVisibilityState = "visible";
  readonly defaultView = new EventTarget();
  private focused = true;

  hasFocus(): boolean { return this.focused; }

  focus(focused: boolean): void {
    this.focused = focused;
    this.defaultView.dispatchEvent(new Event(focused ? "focus" : "blur"));
  }

  show(visible: boolean): void {
    this.visibilityState = visible ? "visible" : "hidden";
    this.dispatchEvent(new Event("visibilitychange"));
  }
}

function mount() {
  const api: Api = {
    ...transport,
    recordAttentionFocus: (body: AttentionFocusIn, options?: { keepalive?: boolean }) => {
      posts.push(body.agent_id);
      keepalivePosts.push({ agentId: body.agent_id, keepalive: options?.keepalive });
      return Promise.resolve();
    },
  };
  page = new FakePage();
  const port = { page, diagnostics: { warn: () => undefined, error: () => undefined } };
  const reporter = (agentId: number | null) => (
    <ApiProvider api={api}>
      <BrowserProvider browser={browser}>
        <PageProvider page={port}>
          <WallClockProvider wallNow={() => Date.now()}>
            <FocusReporter presentedAgentId={agentId} />
          </WallClockProvider>
        </PageProvider>
      </BrowserProvider>
    </ApiProvider>
  );
  const view = render(reporter(null));
  return {
    present: (agentId: number | null) => view.rerender(reporter(agentId)),
    unmount: view.unmount,
  };
}

beforeEach(() => {
  vi.useFakeTimers();
  posts = [];
  keepalivePosts = [];
  browser = fakeBrowser();
  useStore.setState({ activeId: null });
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

it("posts the presented agent on each change and nothing before the first look", () => {
  const { present } = mount();
  expect(posts).toEqual([]);
  present(3);
  present(4);
  present(null);
  expect(posts).toEqual([3, 4, null]);
});

it("repeats the look as a heartbeat while it lasts", () => {
  const { present } = mount();
  present(3);
  act(() => {
    for (let elapsed = 0; elapsed < ATTENTION_HEARTBEAT_MS; elapsed += 60_000) {
      page.defaultView.dispatchEvent(new Event("pointerdown"));
      vi.advanceTimersByTime(60_000);
    }
  });
  expect(posts).toEqual([3, 3]);
});

it("ends the look when the reader goes idle and resumes it on input", () => {
  const { present } = mount();
  present(3);
  act(() => {
    vi.advanceTimersByTime(IDLE_AFTER_MS + IDLE_CHECK_MS);
  });
  expect(posts.at(-1)).toBeNull();
  act(() => {
    page.defaultView.dispatchEvent(new Event("keydown"));
  });
  expect(posts.at(-1)).toBe(3);
});

it("ends the look on blur at once", () => {
  const { present } = mount();
  present(3);
  act(() => page.focus(false));
  expect(posts).toEqual([3, null]);
});

it("ends an open look when the page unmounts", () => {
  const { present, unmount } = mount();
  present(3);
  unmount();
  expect(posts).toEqual([3, null]);
});

it("skips sidebar selections that never become the presented conversation", () => {
  const { present } = mount();
  act(() => useStore.setState({ activeId: 3 }));
  present(3);
  act(() => useStore.setState({ activeId: 4 }));
  expect(posts).toEqual([3]);
  act(() => useStore.setState({ activeId: 5 }));
  expect(posts).toEqual([3]);
  present(5);
  expect(posts).toEqual([3, 5]);
});

it("uses keepalive recordAttentionFocus instead of beacon when the page hides", () => {
  const { present } = mount();
  present(3);
  act(() => page.show(false));
  expect(browser.actions.beaconed).toHaveLength(0);
  expect(keepalivePosts).toEqual([
    { agentId: 3, keepalive: undefined },
    { agentId: null, keepalive: true },
  ]);
});
