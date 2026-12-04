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
let browser: FakeBrowser;
let tab: FakeTab;

function mount() {
  const api: Api = {
    ...cacheOnlyApi(),
    newOperationKey: () => "tab-key",
    recordAttentionFocus: (body: AttentionFocusIn) => {
      posts.push(body.agent_id);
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
  return render(
    <ApiProvider api={api}>
      <BrowserProvider browser={browser}>
        <StreamHubProvider hub={hub}>
          <WallClockProvider wallNow={() => Date.now()}>
            <FocusReporter />
          </WallClockProvider>
        </StreamHubProvider>
      </BrowserProvider>
    </ApiProvider>,
  );
}

function select(agentId: number | null) {
  act(() => useStore.setState({ activeId: agentId }));
}

beforeEach(() => {
  vi.useFakeTimers();
  posts = [];
  browser = fakeBrowser();
  useStore.setState({ activeId: null });
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

it("posts the selected agent on each change and nothing before the first look", () => {
  mount();
  expect(posts).toEqual([]);
  select(3);
  select(4);
  select(null);
  expect(posts).toEqual([3, 4, null]);
});

it("repeats the look as a heartbeat while it lasts", () => {
  mount();
  select(3);
  act(() => {
    for (let elapsed = 0; elapsed < ATTENTION_HEARTBEAT_MS; elapsed += 60_000) {
      tab.page.defaultView.dispatchEvent(new Event("pointerdown"));
      vi.advanceTimersByTime(60_000);
    }
  });
  expect(posts).toEqual([3, 3]);
});

it("ends the look when the reader goes idle and resumes it on input", () => {
  mount();
  select(3);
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
  mount();
  select(3);
  act(() => tab.page.focus(false));
  expect(posts).toEqual([3, null]);
});

it("ends the look by beacon when the page hides, without a second null", () => {
  mount();
  select(3);
  act(() => tab.page.show(false));
  expect(browser.actions.beaconed).toHaveLength(1);
  expect(browser.actions.beaconed[0].url).toMatch(/\/api\/attention\/focus$/);
  expect(JSON.parse(browser.actions.beaconed[0].body)).toEqual({ client_id: "tab-key", agent_id: null });
  expect(posts).toEqual([3]);
});

it("ends an open look when the page unmounts", () => {
  const view = mount();
  select(3);
  view.unmount();
  expect(posts).toEqual([3, null]);
});
