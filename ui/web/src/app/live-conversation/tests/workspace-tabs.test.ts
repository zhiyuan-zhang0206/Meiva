import { act, renderHook } from "@testing-library/react";
import { expect, it } from "vitest";

import { useConversationSelection } from "@/lib/agents/use-conversation-selection";
import { fakeBrowser, pageWrapper } from "@/lib/browser/testing";
import { readWorkspaceFileHistoryState, workspaceTabKey } from "@/lib/context/live-workspace-tab";
import { useStore } from "@/lib/state/store";
import { useLiveWorkspaceTabs } from "../workspace-tabs";

const POLLUTING_PARAMS = ["view", "view_scope", "view_source", "view_via", "view_agent", "lines", "file"];

function expectCleanUrl(href: string, expected: string) {
  expect(href).toBe(expected);
  const { searchParams } = new URL(href);
  for (const param of POLLUTING_PARAMS) {
    expect(searchParams.has(param)).toBe(false);
  }
}

it("keeps isolated state per history entry across push, replace, back, forward, and traverse", () => {
  const browser = fakeBrowser({ href: "http://fake.local/?agent_id=1" });
  let traversed = 0;
  browser.navigation.onTraverse(() => {
    traversed += 1;
  });
  const firstState = { file: "a.md", nested: { line: 1 } };
  browser.navigation.push("http://fake.local/?agent_id=1", firstState);
  firstState.nested.line = 99;
  browser.navigation.push("http://fake.local/?agent_id=1", { file: "b.md" });
  browser.navigation.replace("http://fake.local/?agent_id=1", { file: "b2.md" });

  browser.back();
  expect(traversed).toBe(1);
  expect(browser.navigation.state()).toEqual({ file: "a.md", nested: { line: 1 } });

  browser.back();
  expect(traversed).toBe(2);
  expect(browser.navigation.state()).toBeNull();

  browser.forward();
  browser.forward();
  expect(traversed).toBe(4);
  expect(browser.navigation.state()).toEqual({ file: "b2.md" });

  browser.traverse("http://fake.local/?agent_id=2", { file: "c.md" });
  expect(browser.navigation.location()?.search).toBe("?agent_id=2");
  expect(browser.navigation.state()).toEqual({ file: "c.md" });
});

it("keeps the URL clean while navigating workspace files through history.state", () => {
  const start = "https://meiva.test/?agent_id=305";
  const scope = "agent:node:3";
  const source = "host-doc:agent:3:to-user";
  const page = fakeBrowser({ href: start });
  page.moveTo(start, { routerToken: "keep-me" });
  const mount = () => renderHook(() => useLiveWorkspaceTabs(scope), { wrapper: pageWrapper(page) });
  const view = mount();

  act(() => view.result.current.open(undefined));
  expect(page.actions.pushed).toHaveLength(0);
  expect(page.actions.replaced).toHaveLength(0);

  act(() => view.result.current.open("readme.md", undefined, source));
  expectCleanUrl(page.href(), start);
  expect(readWorkspaceFileHistoryState(page.navigation.state())).toEqual({
    scope,
    path: "readme.md",
    sourceItemId: source,
  });
  expect(page.navigation.state()).toMatchObject({ routerToken: "keep-me" });

  act(() => view.result.current.open("readme.md", undefined, source));
  expect(page.actions.pushed).toHaveLength(1);

  act(() => view.result.current.open("./report.md#L3", "3", source, ["readme.md"]));
  act(() => view.result.current.open("./report.md#L10-20", "10-20", source, ["readme.md"]));
  expectCleanUrl(page.href(), start);
  expect(readWorkspaceFileHistoryState(page.navigation.state())).toMatchObject({
    scope,
    path: "./report.md#L10-20",
    lineRange: "10-20",
    sourceItemId: source,
    via: ["readme.md"],
  });
  expect(view.result.current.tabs).toHaveLength(2);
  expect(page.actions.pushed).toHaveLength(2);
  expect(page.actions.replaced).toHaveLength(1);

  act(() => page.back());
  expectCleanUrl(page.href(), start);
  expect(view.result.current.active?.path).toBe("readme.md");

  act(() => page.back());
  expectCleanUrl(page.href(), start);
  expect(view.result.current.active).toBeUndefined();
  expect(view.result.current.tabs).toHaveLength(2);

  act(() => page.forward());
  expectCleanUrl(page.href(), start);
  expect(view.result.current.active?.path).toBe("readme.md");

  act(() => page.forward());
  expectCleanUrl(page.href(), start);
  expect(view.result.current.active?.lineRange).toBe("10-20");

  view.unmount();
  const reloaded = mount();
  expect(reloaded.result.current.active).toMatchObject({ sourceItemId: source, via: ["readme.md"], lineRange: "10-20" });
  expectCleanUrl(page.href(), start);

  act(() => reloaded.result.current.close(reloaded.result.current.active!));
  expect(reloaded.result.current.active).toBeUndefined();
  expect(page.actions.replaced).toHaveLength(2);
  expect(readWorkspaceFileHistoryState(page.navigation.state())).toBeUndefined();
  expect(page.navigation.state()).toMatchObject({ routerToken: "keep-me" });
  expectCleanUrl(page.href(), start);
});

it("clears workspace file state when switching agents and restores the previous agent file on Back", () => {
  const previousActiveId = useStore.getState().activeId;
  const previousCreating = useStore.getState().creatingAgent;
  useStore.setState({ activeId: null, creatingAgent: false });
  const page = fakeBrowser({ href: "https://meiva.test/?agent_id=305", local: {} });

  const view = renderHook(
    () => {
      useConversationSelection(undefined);
      const id = useStore((state) => state.activeId);
      const scope = id === null ? undefined : `agent:${id}:node`;
      return useLiveWorkspaceTabs(scope);
    },
    { wrapper: pageWrapper(page) },
  );

  try {
    act(() => view.result.current.open("notes/plan.md"));
    expectCleanUrl(page.href(), "https://meiva.test/?agent_id=305");
    expect(view.result.current.active?.path).toBe("notes/plan.md");

    act(() => useStore.getState().setActiveId(306));
    expectCleanUrl(page.href(), "https://meiva.test/?agent_id=306");
    expect(readWorkspaceFileHistoryState(page.navigation.state())).toBeUndefined();
    expect(view.result.current.active).toBeUndefined();

    act(() => page.back());
    expectCleanUrl(page.href(), "https://meiva.test/?agent_id=305");
    expect(useStore.getState().activeId).toBe(305);
    expect(view.result.current.active?.path).toBe("notes/plan.md");
  } finally {
    view.unmount();
    useStore.setState({ activeId: previousActiveId, creatingAgent: previousCreating });
  }
});

it("deduplicates host-doc synthesized sourceItemId with direct workspace files while keeping real reply sources distinct", () => {
  const fromToUser = { path: "src/app.py#L8-L9", lineRange: "8-9", sourceItemId: "host-doc:agent:0:to-user" };
  const fromFiles = { path: "src/app.py" };
  const fromReply = { path: "src/app.py#L8-L9", lineRange: "8-9", sourceItemId: "reply-item-1" };

  expect(workspaceTabKey(fromToUser)).toBe(workspaceTabKey(fromFiles));
  expect(workspaceTabKey(fromReply)).not.toBe(workspaceTabKey(fromFiles));

  const page = fakeBrowser({ href: "https://meiva.test/?agent_id=305" });
  const view = renderHook(() => useLiveWorkspaceTabs("agent:node:3"), { wrapper: pageWrapper(page) });

  act(() => view.result.current.open(fromToUser.path, fromToUser.lineRange, fromToUser.sourceItemId));
  act(() => view.result.current.open(fromFiles.path));
  expect(view.result.current.tabs).toHaveLength(1);
  expect(view.result.current.active).toMatchObject({ path: "src/app.py", sourceItemId: undefined });
  expect(page.actions.pushed).toHaveLength(1);
  expect(page.actions.replaced).toHaveLength(1);

  act(() => view.result.current.open(fromReply.path, fromReply.lineRange, fromReply.sourceItemId));
  expect(view.result.current.tabs).toHaveLength(2);
  expect(view.result.current.active).toMatchObject({ path: "src/app.py#L8-L9", sourceItemId: "reply-item-1" });
});

it("stores directory tabs in history.state, deduplicates trailing slashes, and restores on Back and reload", () => {
  const start = "https://meiva.test/?agent_id=305";
  const scope = "agent:node:3";
  const page = fakeBrowser({ href: start });
  const mount = () => renderHook(() => useLiveWorkspaceTabs(scope), { wrapper: pageWrapper(page) });
  const view = mount();

  act(() => view.result.current.open("~/project/docs/"));
  expectCleanUrl(page.href(), start);
  expect(view.result.current.active).toMatchObject({ path: "~/project/docs/", kind: "dir" });
  expect(readWorkspaceFileHistoryState(page.navigation.state())).toEqual({
    scope,
    path: "~/project/docs/",
    kind: "dir",
  });

  // Upgrading a slashless path that turned out to be a directory replaces the same tab.
  act(() => view.result.current.open("~/project/docs", undefined, undefined, undefined, "dir"));
  expect(view.result.current.tabs).toHaveLength(1);
  expect(page.actions.pushed).toHaveLength(1);
  expect(page.actions.replaced).toHaveLength(1);

  // Opening a file inside the directory pushes a new entry; Back returns to the directory.
  act(() => view.result.current.open("/Users/demo/project/docs/guide.md"));
  expect(view.result.current.active?.kind).toBeUndefined();
  act(() => page.back());
  expectCleanUrl(page.href(), start);
  expect(view.result.current.active).toMatchObject({ path: "~/project/docs", kind: "dir" });

  view.unmount();
  const reloaded = mount();
  expect(reloaded.result.current.active).toMatchObject({ path: "~/project/docs", kind: "dir" });

  // Navigating up to the workspace root stores "./" so history.state validates and restores on reload.
  act(() => reloaded.result.current.open("./", undefined, undefined, undefined, "dir"));
  expectCleanUrl(page.href(), start);
  expect(readWorkspaceFileHistoryState(page.navigation.state())).toEqual({
    scope,
    path: "./",
    kind: "dir",
  });
  reloaded.unmount();
  const reloadedRoot = mount();
  expect(reloadedRoot.result.current.active).toMatchObject({ path: "./", kind: "dir" });
});
