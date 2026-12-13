import { act, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { fakeBrowser, pageWrapper, type FakeBrowser } from "@/lib/browser/testing";

import { PUSHED_ENTRY } from "./reference-url";
import { useWorkspaceFileHistory } from "./workspace-file-history";
import { ongoingTab, useWorkspaceFileStore } from "./workspace-file-store";

// meiva:note
// The workspace file viewer moves through the page's history (user ruling 2026-11-20): every open is
// an entry, the browser's Back and Forward restore the file the address names, and a shared address
// opens the same file.
// meiva:link ui/web/src/docs/frontend-state/navigation-history.md
const ORIGIN = "https://meiva.test";
const store = () => useWorkspaceFileStore.getState();

function mount(page: FakeBrowser, activeId: number | null = 7, onOpenFile?: () => void) {
  return renderHook(({ id }) => useWorkspaceFileHistory(id, onOpenFile), { initialProps: { id: activeId }, wrapper: pageWrapper(page) });
}

afterEach(() => {
  useWorkspaceFileStore.setState({ activeFile: null, navigator: null, tabs: {}, recent: [], maximized: false });
});

describe("workspace file history", () => {
  it("opens the panel for a file deep link, repeated opens, and file history traversal", () => {
    const file = store().openFile;
    const url = `${ORIGIN}/?agent_id=7&file=notes.md`;
    const page = fakeBrowser({ href: url });
    const onOpenFile = vi.fn();
    mount(page, null, onOpenFile);
    expect(onOpenFile).toHaveBeenCalledTimes(1);

    const target = { agentId: 7, path: "notes.md" };
    act(() => file(target));
    act(() => file(target));
    expect(onOpenFile).toHaveBeenCalledTimes(3);
    act(() => page.traverse(`${ORIGIN}/?agent_id=7`));
    expect(onOpenFile).toHaveBeenCalledTimes(3);
    act(() => page.traverse(url));
    expect(onOpenFile).toHaveBeenCalledTimes(4);
    expect(store().activeFile).toEqual(target);
  });
  it("signals the destination alias when Ongoing navigation leaves another agent's Inspector", () => {
    const page = fakeBrowser({ href: `${ORIGIN}/?agent_id=7` });
    const opened = vi.fn();
    mount(page, 7, opened);
    act(() => store().selectTab(ongoingTab(8)));
    expect(opened).toHaveBeenLastCalledWith(8);
    const address = page.href();
    act(() => page.traverse(`${ORIGIN}/?agent_id=7`));
    expect(opened).toHaveBeenCalledTimes(1);
    act(() => page.traverse(address));
    expect(opened).toHaveBeenLastCalledWith(8);
    expect(store().activeFile).toEqual(ongoingTab(8));
  });

  it("reuses the fixed Ongoing tab for explicit aliases and preserves ordinary line-range tabs", () => {
    const path = "/Users/runner/.meiva/workspaces/7/ongoing.md";
    const page = fakeBrowser({ href: `${ORIGIN}/?agent_id=7&view=${path}` });
    mount(page);
    expect(store().activeFile).toEqual(ongoingTab(7));
    expect(store().tabs[7]).toBeUndefined();

    const line = { agentId: 7, path: ongoingTab(7).path, lineRange: "3" };
    act(() => store().openFile(line));
    expect(store().activeFile).toEqual(line);
    expect(page.actions.pushed).toHaveLength(1);
    act(() => store().selectTab(ongoingTab(7)));
    expect(store().activeFile).toEqual(ongoingTab(7));
    act(() => store().closeTab(line));
    expect(store().activeFile).toEqual(ongoingTab(7));
  });

  it("pushes an entry per opened file, drops an old to-user chain, and replaces a new line range in place", () => {
    const page = fakeBrowser({ href: `${ORIGIN}/?agent_id=7&file=notes.md` });
    mount(page);
    act(() => store().openFile({ agentId: 7, path: "/w/src/main.py" }));
    expect(page.href()).toBe(`${ORIGIN}/?agent_id=7&view=/w/src/main.py&view_agent=7`);
    expect(page.actions.pushed).toHaveLength(1);
    expect(Reflect.get(page.actions.pushed[0].state as object, PUSHED_ENTRY)).toBe(true);

    act(() => store().openFile({ agentId: 7, path: "/w/src/main.py", lineRange: "10-20" }));
    expect(page.actions.pushed).toHaveLength(1);
    expect(page.href()).toBe(`${ORIGIN}/?agent_id=7&view=/w/src/main.py&view_agent=7&lines=10-20`);

    act(() => store().openFile({ agentId: 7, path: "/w/docs/readme.md" }));
    expect(page.actions.pushed).toHaveLength(2);
  });

  it("goes Back through the browser and restores the file the address names on Back and Forward", () => {
    const page = fakeBrowser({ href: `${ORIGIN}/?agent_id=7` });
    mount(page);
    act(() => store().openFile({ agentId: 7, path: "/w/a.py" }));
    const first = page.href();
    act(() => store().openFile({ agentId: 7, path: "/w/b.py" }));
    act(() => store().goBack());
    expect(page.actions.backs).toBe(1);
    act(() => page.traverse(first));
    expect(store().activeFile).toEqual({ agentId: 7, path: "/w/a.py" });
    act(() => page.traverse(`${ORIGIN}/?agent_id=7`));
    expect(store().activeFile).toBeNull();
    act(() => page.traverse(`${ORIGIN}/?agent_id=7&view=/w/b.py&view_agent=7&lines=3`));
    expect(store().activeFile).toEqual({ agentId: 7, path: "/w/b.py", lineRange: "3" });
  });

  // meiva:note
  // `view_agent` names the machine that reads the file; the conversation is `agent_id`.
  it("opens the file a shared or reloaded address names, and keeps it through the first agent selection", () => {
    const page = fakeBrowser({ href: `${ORIGIN}/?agent_id=7&view=/w/report.md&view_agent=9` });
    const view = mount(page, null);
    expect(store().activeFile).toEqual({ agentId: 7, path: "/w/report.md", machineAgentId: 9 });
    view.rerender({ id: 7 });
    expect(store().activeFile).toEqual({ agentId: 7, path: "/w/report.md", machineAgentId: 9 });
    view.rerender({ id: 8 });
    expect(store().activeFile).toBeNull();
    act(() => store().openFile({ agentId: 8, path: "/w/c.md" }));
    view.rerender({ id: null });
    expect(store().activeFile?.path).toBe("/w/c.md");
    view.rerender({ id: 9 });
    expect(store().activeFile).toBeNull();
  });

  it("returns home as a new entry, and drops the file from the current entry when the panel closes", () => {
    const page = fakeBrowser({ href: `${ORIGIN}/?agent_id=7` });
    mount(page);
    act(() => store().openFile({ agentId: 7, path: "/w/a.py" }));
    act(() => store().selectTab(null));
    expect(store().activeFile).toBeNull();
    expect(page.actions.pushed).toHaveLength(2);
    expect(page.href()).toBe(`${ORIGIN}/?agent_id=7`);

    act(() => store().openFile({ agentId: 7, path: "/w/a.py" }));
    act(() => store().closeFile());
    expect(store().activeFile).toBeNull();
    expect(page.actions.pushed).toHaveLength(3);
    expect(page.href()).toBe(`${ORIGIN}/?agent_id=7`);
  });

  it("closes the file in place when its entry was not one the panel pushed", () => {
    const page = fakeBrowser({ href: `${ORIGIN}/?agent_id=7&view=/w/a.py&view_agent=7` });
    mount(page);
    act(() => store().goBack());
    expect(page.actions.backs).toBe(0);
    expect(store().activeFile).toBeNull();
    expect(page.href()).toBe(`${ORIGIN}/?agent_id=7`);
  });

  // meiva:note
  // Every file opened in a conversation is a tab there; selecting one is an entry like opening it,
  // and closing the one on show moves to its neighbour in place.
  it("keeps opened files as tabs, selects them as entries and closes to the neighbour in place", () => {
    const page = fakeBrowser({ href: `${ORIGIN}/?agent_id=7` });
    mount(page);
    act(() => store().openFile({ agentId: 7, path: "/w/a.py" }));
    act(() => store().openFile({ agentId: 7, path: "/w/b.py" }));
    act(() => store().openFile({ agentId: 7, path: "/w/c.py" }));
    expect(store().tabs[7].map((tab) => tab.path)).toEqual(["/w/a.py", "/w/b.py", "/w/c.py"]);
    expect(store().recent.map((tab) => tab.path)).toEqual(["/w/c.py", "/w/b.py", "/w/a.py"]);

    act(() => store().selectTab(store().tabs[7][0]));
    expect(store().activeFile?.path).toBe("/w/a.py");
    expect(page.actions.pushed).toHaveLength(4);

    act(() => store().closeTab(store().tabs[7][0]));
    expect(store().activeFile?.path).toBe("/w/b.py");
    expect(page.actions.pushed).toHaveLength(4);
    expect(page.href()).toContain("view=/w/b.py");

    act(() => store().selectTab(null));
    expect(store().activeFile).toBeNull();
    expect(store().tabs[7]).toHaveLength(2);

    act(() => page.traverse(`${ORIGIN}/?agent_id=7&view=/w/d.py&view_agent=7`));
    expect(store().tabs[7].map((tab) => tab.path)).toEqual(["/w/b.py", "/w/c.py", "/w/d.py"]);
  });

  // meiva:note
  // A link from before the panel had tabs named its document by the to-user `file` chain; it opens
  // the last file of that chain as a tab.
  it("opens the last file of an old to-user chain link as a tab", () => {
    const page = fakeBrowser({ href: `${ORIGIN}/?agent_id=7&file=reports/a.md&file=reports/b.md` });
    mount(page);
    expect(store().activeFile).toEqual({ agentId: 7, path: "reports/b.md" });
    expect(store().tabs[7].map((tab) => tab.path)).toEqual(["reports/b.md"]);
  });
});
