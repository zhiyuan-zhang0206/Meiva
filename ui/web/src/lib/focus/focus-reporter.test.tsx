import { act, cleanup, render } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { BrowserProvider } from "../browser/browser-provider";
import { fakeBrowser, type FakeBrowser } from "../browser/testing";
import type { AgentUuid, AttentionFocusIn } from "../contracts/types";
import { ATTENTION_HEARTBEAT_MS } from "../contracts/constants-generated";
import { useStore } from "../state/store";
import { transport } from "@/lib/transport/tests/fake-api";
import { FakePage } from "@/lib/transport/tests/fake-page";

import type { Api } from "../transport/api";
import { ApiProvider, PageProvider, WallClockProvider } from "../transport/transport-context";
import { FocusReporter } from "./focus-reporter";
import { IDLE_AFTER_MS, IDLE_CHECK_MS } from "./focus-plan";

const [A3, A4, A5] = [3, 4, 5].map((n) => `0190a000-0000-7000-8000-00000000000${n}` as AgentUuid);

let posts: (string | null)[];
let keepalivePosts: { agentUuid: string | null; keepalive?: boolean }[];
let browser: FakeBrowser;
let page: FakePage;

function mount() {
  const api: Api = {
    ...transport,
    recordAttentionFocus: (body: AttentionFocusIn, options?: { keepalive?: boolean }) => {
      posts.push(body.agent_uuid);
      keepalivePosts.push({ agentUuid: body.agent_uuid, keepalive: options?.keepalive });
      return Promise.resolve();
    },
  };
  page = new FakePage();
  const port = { page, diagnostics: { warn: () => undefined, error: () => undefined } };
  const reporter = (agentUuid: AgentUuid | null) => (
    <ApiProvider api={api}>
      <BrowserProvider browser={browser}>
        <PageProvider page={port}>
          <WallClockProvider wallNow={() => Date.now()}>
            <FocusReporter presentedAgentUuid={agentUuid} />
          </WallClockProvider>
        </PageProvider>
      </BrowserProvider>
    </ApiProvider>
  );
  const view = render(reporter(null));
  return {
    present: (agentUuid: AgentUuid | null) => view.rerender(reporter(agentUuid)),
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
  present(A3);
  present(A4);
  present(null);
  expect(posts).toEqual([A3, A4, null]);
});

it("repeats the look as a heartbeat while it lasts", () => {
  const { present } = mount();
  present(A3);
  act(() => {
    for (let elapsed = 0; elapsed < ATTENTION_HEARTBEAT_MS; elapsed += 60_000) {
      page.defaultView.dispatchEvent(new Event("pointerdown"));
      vi.advanceTimersByTime(60_000);
    }
  });
  expect(posts).toEqual([A3, A3]);
});

it("ends the look when the reader goes idle and resumes it on input", () => {
  const { present } = mount();
  present(A3);
  act(() => {
    vi.advanceTimersByTime(IDLE_AFTER_MS + IDLE_CHECK_MS);
  });
  expect(posts.at(-1)).toBeNull();
  act(() => {
    page.defaultView.dispatchEvent(new Event("keydown"));
  });
  expect(posts.at(-1)).toBe(A3);
});

it("ends the look on blur at once", () => {
  const { present } = mount();
  present(A3);
  act(() => page.focus(false));
  expect(posts).toEqual([A3, null]);
});

it("ends an open look when the page unmounts", () => {
  const { present, unmount } = mount();
  present(A3);
  unmount();
  expect(posts).toEqual([A3, null]);
});

it("skips sidebar selections that never become the presented conversation", () => {
  const { present } = mount();
  act(() => useStore.setState({ activeId: 3 }));
  present(A3);
  act(() => useStore.setState({ activeId: 4 }));
  expect(posts).toEqual([A3]);
  act(() => useStore.setState({ activeId: 5 }));
  expect(posts).toEqual([A3]);
  present(A5);
  expect(posts).toEqual([A3, A5]);
});

it("uses keepalive recordAttentionFocus instead of beacon when the page hides", () => {
  const { present } = mount();
  present(A3);
  act(() => page.show(false));
  expect(browser.actions.beaconed).toHaveLength(0);
  expect(keepalivePosts).toEqual([
    { agentUuid: A3, keepalive: undefined },
    { agentUuid: null, keepalive: true },
  ]);
});
