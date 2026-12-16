import { act, cleanup, render } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { BrowserProvider } from "../browser/browser-provider";
import { fakeBrowser, type FakeBrowser } from "../browser/testing";
import type { AttentionFocusIn } from "../contracts/types";
import { ATTENTION_HEARTBEAT_MS } from "../contracts/constants-generated";
import { useStore } from "../state/store";
import type { Api } from "../transport/api";
import { StreamHub } from "../transport/stream/stream-hub";
import { FakeNetwork, FakeTab } from "../transport/stream/tests/fake-stream";
import { cacheOnlyApi } from "../transport/tests/api/api-provider";
import { ApiProvider, StreamHubProvider, WallClockProvider } from "../transport/transport-context";
import { FocusReporter } from "./focus-reporter";
import { IDLE_AFTER_MS, IDLE_CHECK_MS } from "./focus-plan";

let posts: (number | null)[];
let keepalivePosts: { agentId: number | null; keepalive?: boolean }[];
let browser: FakeBrowser;
let tab: FakeTab;

function mount(frozenChat = false) {
  const api: Api = {
    ...cacheOnlyApi(),
    newOperationKey: () => "tab-key",
    recordAttentionFocus: (body: AttentionFocusIn, options?: { keepalive?: boolean }) => {
      posts.push(body.agent_id);
      keepalivePosts.push({ agentId: body.agent_id, keepalive: options?.keepalive });
      return Promise.resolve();
    },
  };
  tab = new FakeTab({
    network: new FakeNetwork(),
    capability: "legacy",
    wallNow: () => Date.now(),
    secureContext: true,
  });
  const hub = new StreamHub(
    tab.transport,
    { checkAuth: () => Promise.resolve({ authenticated: true }), sessionInvalid: () => undefined },
    "",
  );
  const reporter = (agentId: number | null) => (
    <ApiProvider api={api} frozenChat={frozenChat}>
      <BrowserProvider browser={browser}>
        <StreamHubProvider hub={hub}>
          <WallClockProvider wallNow={() => Date.now()}>
            <FocusReporter presentedAgentId={agentId} />
          </WallClockProvider>
        </StreamHubProvider>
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
      tab.page.defaultView.dispatchEvent(new Event("pointerdown"));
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
    tab.page.defaultView.dispatchEvent(new Event("keydown"));
  });
  expect(posts.at(-1)).toBe(3);
});

it("ends the look on blur at once", () => {
  const { present } = mount();
  present(3);
  act(() => tab.page.focus(false));
  expect(posts).toEqual([3, null]);
});

it("ends the look by beacon when the page hides, without a second null", () => {
  const { present } = mount();
  present(3);
  act(() => tab.page.show(false));
  expect(browser.actions.beaconed).toHaveLength(1);
  expect(browser.actions.beaconed[0].url).toMatch(/\/api\/attention\/focus$/);
  expect(JSON.parse(browser.actions.beaconed[0].body)).toEqual({ client_id: "tab-key", agent_id: null });
  expect(posts).toEqual([3]);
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

it("uses keepalive recordAttentionFocus instead of beacon when frozenChat hides", () => {
  const { present } = mount(true);
  present(3);
  act(() => tab.page.show(false));
  expect(browser.actions.beaconed).toHaveLength(0);
  expect(keepalivePosts).toEqual([
    { agentId: 3, keepalive: undefined },
    { agentId: null, keepalive: true },
  ]);
});
