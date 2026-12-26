import { notifyManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, type RenderOptions, screen, within } from "@testing-library/react";
import { renderWithBrowser } from "@/test-support/render";
import { useState, type ComponentProps, type ReactElement, type ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import type { AgentUuid, BackendTimelineItem } from "@/lib/contracts/types";
import { LiveChatViewProvider, WallClockProvider, type LiveContinuationView } from "@/lib/transport/transport-context";
import { ApiError } from "@/lib/transport/api";
import { liveWorkspaceQueryKey } from "@/lib/context/use-to-user";
import { readWorkspaceFileHistoryState, withWorkspaceFileHistoryState } from "@/lib/context/live-workspace-tab";

notifyManager.setScheduler((cb) => {
  cb();
});

// meiva:note
// The panel renders the real CurrentInspector directly. A test that cares whether Inspector mode
// is mounted reads `shared-inspector`, the panel's own wrapper, so nothing replaces the
// inspector module.
import { CurrentSharedContextPanel } from "./shared-context-panel";
import { HTML_PREVIEW_STALE_TIME_MS, htmlPreviewQueryKey } from "./workspace-file-view";
import { ItemView } from "@/components/timeline/item";
import { useWorkspaceFileStore } from "@/lib/context/workspace-file-store";

let qc: QueryClient;

// meiva:note
// Inspector reads time from the same clock owner as the rest of the page.
function PanelWrapper({ children }: { children: ReactNode }) {
  return (
    <WallClockProvider wallNow={() => Date.now()}>
      <QueryClientProvider client={qc}>{children}</QueryClientProvider>
    </WallClockProvider>
  );
}

function renderPanel(ui: ReactElement, options?: RenderOptions) {
  return renderWithBrowser(ui, { wrapper: PanelWrapper, ...options });
}

const AGENT: AgentUuid = "0190a000-0000-7000-8000-000000000007";
const emptyDocument: NonNullable<LiveContinuationView["readDocument"]> = () =>
  Promise.resolve({ content: null, modified_at: null });

beforeEach(() => {
  useWorkspaceFileStore.setState({ maximized: false, treeOpen: false });
  window.history.replaceState(null, "", "/");
  qc = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

it("renders current workspace document and separates absence from refusal", async () => {
  const agent = "0190a000-0000-7000-8000-000000000001";
  const node = "mini";
  const readDocument = vi.fn<NonNullable<LiveContinuationView["readDocument"]>>(() => Promise.resolve(
    { content: "# Current work\n[Private](/private/notes.md)", modified_at: "2026-12-13T08:00:00Z" },
  ));
  function CurrentPanel() {
    return (
      <CurrentSharedContextPanel
        metadata={{ node, harness: "codex" }}
        conversation={{ agent, readDocument }}
        mobile={false}
        onClose={vi.fn()}
        inspecting={false}
        onDocument={vi.fn()}
        onInspect={vi.fn()}
      />
    );
  }
  renderPanel(<CurrentPanel />);
  expect(await screen.findByRole("heading", { name: "Current work" })).toBeTruthy();
  expect(screen.queryByRole("link", { name: "Private" })).toBeNull();
  expect(screen.getByTestId("path-bar").textContent).toContain("to_user.md");
  expect(readDocument.mock.calls.map(([kind]) => kind)).toEqual(["to-user"]);
  readDocument.mockRejectedValueOnce(new ApiError(403, "Denied"));
  await act(() => qc.invalidateQueries({ queryKey: [...liveWorkspaceQueryKey(agent, node), "to-user"] }));
  expect(await screen.findByTestId("document-failure")).toBeTruthy();

  readDocument.mockResolvedValueOnce({ content: "## New work", modified_at: "2026-12-13T09:00:00Z" });
  await act(() => qc.invalidateQueries({ queryKey: [...liveWorkspaceQueryKey(agent, node), "to-user"] }));
  expect(await screen.findByRole("heading", { name: "New work" })).toBeTruthy();
});

function readingArea(): HTMLDivElement {
  return screen.getByTestId("shared-document").querySelector<HTMLDivElement>('[data-slot="scroll-area-viewport"]')!;
}

function follows(first: Element, second: Element): boolean {
  return Boolean(first.compareDocumentPosition(second) & Node.DOCUMENT_POSITION_FOLLOWING);
}

it("opens Host document references, keeps tree folders and file tabs, and restores document scroll", async () => {
  const agent = "0190a000-0000-7000-8000-000000000001";
  const node = "mini";
  const modified_at = "2026-12-13T08:00:00Z";
  const root = { kind: "workspace", path: "", agent_id: null } as const;
  const source = `host-doc:${agent}:0:to-user`;
  const report = { path: "reports/a.md", name: "a.md", kind: "file", size: 11, modified_at } as const;
  const loadImage = vi.fn((path: string) => `/media?path=${encodeURIComponent(path)}`);
  const workspace: NonNullable<LiveContinuationView["workspace"]> = {
    preview: vi.fn(),
    list: (path) => Promise.resolve({ path: path ?? "", root, parent: path ? "" : null, truncated: false,
      entries: path ? [report] : [{ path: "reports", name: "reports", kind: "dir", size: null, modified_at }] }),
    content: (path) => Promise.resolve({ path: path.replace(/^\.\//, "").split("#", 1)[0], root,
      name: "a.md", extension: ".md", size: 11, binary: false, content: "# Report", modified_at }),
    url: loadImage,
  };
  const readDocument: NonNullable<LiveContinuationView["readDocument"]> = () => Promise.resolve({
    modified_at,
    content: "# Shared notes\n[Read report](./reports/a.md#L2)\n![Plot](./plot.png)",
  });
  const open = vi.fn();
  function Panel() {
    const [active, select] = useState<LiveContinuationView["workspaceFile"]>();
    const [tabs, setTabs] = useState<NonNullable<LiveContinuationView["workspaceTabs"]>>([]);
    return <CurrentSharedContextPanel metadata={{ node, harness: "codex" }}
      conversation={{ agent, workspace, readDocument, workspaceFile: active, workspaceTabs: tabs,
        openWorkspaceFile: (path, lineRange, sourceItemId, via) => {
          open(path, lineRange, sourceItemId, via);
          const next = path ? { path, lineRange, sourceItemId, via } : undefined;
          select(next);
          if (next) setTabs((old) => [...old.filter((file) => file.path !== path), next]);
        },
        closeWorkspaceTab: (file) => { setTabs((old) => old.filter((tab) => tab !== file)); select(undefined); },
      }}
      mobile={false} inspecting={false}
      onDocument={vi.fn()} onClose={vi.fn()} onInspect={vi.fn()} />;
  }
  renderPanel(<Panel />);
  await screen.findByRole("img", { name: "Plot" });
  expect(loadImage).toHaveBeenCalledWith("./plot.png", source, undefined);
  readingArea().scrollTop = 240;
  fireEvent.click(screen.getByRole("link", { name: "Read report" }));
  expect(open).toHaveBeenLastCalledWith("./reports/a.md#L2", "2", source, undefined);
  expect(await screen.findByTestId("workspace-code-content")).toBeTruthy();
  expect(screen.getByTestId("file-line-range-badge").textContent).toBe("#L2");
  fireEvent.click(screen.getByRole("button", { name: "Edit the path" }));
  const pathInput = screen.getByRole("textbox", { name: "Path" });
  fireEvent.keyDown(pathInput, { key: "Escape" });
  expect(screen.queryByRole("textbox", { name: "Path" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Workspace" }));
  expect(await screen.findByRole("menuitem", { name: "reports" })).toBeTruthy();
  fireEvent.click(screen.getByRole("menuitem", { name: "reports" }));
  expect(await screen.findByRole("menuitem", { name: "a.md" })).toBeTruthy();
  fireEvent.keyDown(document, { key: "Escape" });

  fireEvent.click(screen.getByRole("tab", { name: "Files" }));
  fireEvent.click(await screen.findByRole("button", { name: "reports" }));
  fireEvent.click(await screen.findByRole("button", { name: "a.md" }));
  expect(await screen.findByRole("heading", { name: "Report" })).toBeTruthy();
  fireEvent.click(screen.getByRole("tab", { name: "Shared context" }));
  expect(readingArea().scrollTop).toBe(240);
  expect(screen.getAllByRole("tab", { name: "a.md" })).toHaveLength(2);

  act(() => useWorkspaceFileStore.getState().setMaximized(true));
  expect(screen.getByRole("tree")).toBeTruthy();
  expect(screen.getByTestId("path-bar")).toBeTruthy();
  expect(screen.getByRole("button", { name: "a.md" })).toBeTruthy();
  expect(screen.getByRole("heading", { name: "Shared notes" })).toBeTruthy();
  expect(follows(screen.getByRole("heading", { name: "Shared notes" }), screen.getByTestId("file-tree"))).toBe(true);
});

it("refreshes both the active file preview and directory tree from the path bar Refresh button", async () => {
  const modified_at = "2026-12-13T08:00:00Z";
  const root = { kind: "workspace", path: "", agent_id: null } as const;
  let version = 1;
  const list = vi.fn(() => Promise.resolve({
    path: "",
    root,
    parent: null,
    truncated: false,
    entries: version === 1
      ? [{ path: "report.md", name: "report.md", kind: "file" as const, size: 10, modified_at }]
      : [
        { path: "report.md", name: "report.md", kind: "file" as const, size: 10, modified_at },
        { path: "extra.md", name: "extra.md", kind: "file" as const, size: 5, modified_at },
      ],
  }));
  const content = vi.fn(() => Promise.resolve({
    path: "report.md",
    root,
    name: "report.md",
    extension: ".md",
    size: version === 1 ? 10 : 20,
    binary: false,
    content: version === 1 ? "# Version 1" : "# Version 2",
    modified_at,
  }));
  const workspace: NonNullable<LiveContinuationView["workspace"]> = {
    preview: vi.fn(),
    list,
    content,
    url: (path: string) => `/media?path=${encodeURIComponent(path)}`,
  };

  renderPanel(
    <CurrentSharedContextPanel
      metadata={{ node: "mini", harness: "codex" }}
      conversation={{
        agent: AGENT,
        workspace,
        readDocument: emptyDocument,
        workspaceFile: { path: "report.md" },
        workspaceTabs: [{ path: "report.md" }],
        openWorkspaceFile: vi.fn(),
        closeWorkspaceTab: vi.fn(),
      }}
      mobile={false}
      inspecting={false}
      onDocument={vi.fn()}
      onClose={vi.fn()}
      onInspect={vi.fn()}
    />,
  );

  expect(await screen.findByRole("heading", { name: "Version 1" })).toBeTruthy();
  fireEvent.click(screen.getByTestId("file-tree-toggle"));
  expect(await screen.findByRole("button", { name: "report.md" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "extra.md" })).toBeNull();

  const refreshBtn = screen.getByTestId("file-refresh-button");
  expect(refreshBtn.getAttribute("aria-label")).toBe("Refresh");
  expect(screen.getByTestId("path-bar").contains(refreshBtn)).toBe(true);

  const listCallsBefore = list.mock.calls.length;
  const contentCallsBefore = content.mock.calls.length;
  version = 2;
  fireEvent.click(refreshBtn);

  // Refetches both directory tree and open file while keeping content visible.
  expect(await screen.findByRole("heading", { name: "Version 2" })).toBeTruthy();
  expect(await screen.findByRole("button", { name: "extra.md" })).toBeTruthy();
  expect(list.mock.calls.length).toBeGreaterThan(listCallsBefore);
  expect(content.mock.calls.length).toBeGreaterThan(contentCallsBefore);
});

it("keeps a fresh HTML preview grant across path bar Refresh when unchanged or only modified_at advances, and re-mints when failed or stale", async () => {
  const root = { kind: "workspace", path: "", agent_id: null } as const;
  let modifiedAt = "2026-12-25T10:00:00Z";
  let tokenSeq = 0;
  let previewShouldFail = false;
  const preview = vi.fn((path: string) => {
    if (previewShouldFail) {
      return Promise.reject(new ApiError(503, "Preview unavailable"));
    }
    tokenSeq += 1;
    return Promise.resolve({ url: `/api/preview/tok-${tokenSeq}/${path}`, basePath: "" });
  });
  const list = vi.fn(() => Promise.resolve({
    path: "",
    root,
    parent: null,
    truncated: false,
    entries: [{ path: "reports/a.html", name: "a.html", kind: "file" as const, size: 10, modified_at: modifiedAt }],
  }));
  const content = vi.fn(() => Promise.resolve({
    path: "reports/a.html",
    root,
    name: "a.html",
    extension: ".html",
    size: 10,
    binary: false,
    content: "<h1>Report</h1>",
    modified_at: modifiedAt,
  }));
  const workspace: NonNullable<LiveContinuationView["workspace"]> = {
    preview,
    list,
    content,
    url: (path: string) => `/media?path=${encodeURIComponent(path)}`,
  };
  const target = { path: "reports/a.html", sourceItemId: "reply-1", via: ["notes.md"] };

  renderPanel(
    <CurrentSharedContextPanel
      metadata={{ node: "mini", harness: "codex" }}
      conversation={{
        agent: AGENT,
        workspace,
        readDocument: emptyDocument,
        workspaceFile: target,
        workspaceTabs: [target],
        openWorkspaceFile: vi.fn(),
        closeWorkspaceTab: vi.fn(),
      }}
      mobile={false}
      inspecting={false}
      onDocument={vi.fn()}
      onClose={vi.fn()}
      onInspect={vi.fn()}
    />,
  );

  // 1) Initial preview succeeds with tok-1.
  const frame = await screen.findByTestId("workspace-html");
  const initialSrc = "/api/preview/tok-1/reports/a.html?v=2026-12-25T10%3A00%3A00Z";
  expect(frame.getAttribute("src")).toBe(initialSrc);
  expect(preview).toHaveBeenCalledTimes(1);

  const refreshBtn = screen.getByTestId("file-refresh-button");

  // 2) Unchanged file + fresh token -> Refresh re-checks content without re-minting or changing src.
  const contentBefore = content.mock.calls.length;
  await act(async () => {
    fireEvent.click(refreshBtn);
    await Promise.resolve();
  });
  await vi.waitFor(() => {
    expect(content.mock.calls.length).toBeGreaterThan(contentBefore);
  });
  expect(preview).toHaveBeenCalledTimes(1);
  expect(screen.getByTestId("workspace-html").getAttribute("src")).toBe(initialSrc);

  // 3) Updated modified_at + fresh token -> Refresh updates only ?v= while reusing tok-1.
  modifiedAt = "2026-12-25T10:05:00Z";
  await act(async () => {
    fireEvent.click(refreshBtn);
    await Promise.resolve();
  });
  await vi.waitFor(() => {
    expect(screen.getByTestId("workspace-html").getAttribute("src")).toBe(
      "/api/preview/tok-1/reports/a.html?v=2026-12-25T10%3A05%3A00Z",
    );
  });
  expect(preview).toHaveBeenCalledTimes(1);

  // 4) Stale grant (>25m past staleTime, without invalidation) -> Refresh re-mints tok-2.
  const previewKey = htmlPreviewQueryKey(`${AGENT}:mini`, target.path, target.sourceItemId, target.via);
  const cachedPreview = qc.getQueryData(previewKey);
  qc.setQueryData(previewKey, cachedPreview, {
    updatedAt: Date.now() - HTML_PREVIEW_STALE_TIME_MS - 1,
  });
  await act(async () => {
    fireEvent.click(refreshBtn);
    await Promise.resolve();
  });
  await vi.waitFor(() => {
    expect(screen.getByTestId("workspace-html").getAttribute("src")).toBe(
      "/api/preview/tok-2/reports/a.html?v=2026-12-25T10%3A05%3A00Z",
    );
  });
  expect(preview).toHaveBeenCalledTimes(2);

  // 5) Failed grant -> Refresh re-mints tok-3 and recovers.
  previewShouldFail = true;
  await act(async () => {
    await qc.invalidateQueries({ queryKey: ["workspace-html-preview"] });
  });
  expect(await screen.findByText("Preview unavailable")).toBeTruthy();
  expect(preview).toHaveBeenCalledTimes(3);

  previewShouldFail = false;
  await act(async () => {
    fireEvent.click(refreshBtn);
    await Promise.resolve();
  });
  await vi.waitFor(() => {
    expect(screen.getByTestId("workspace-html").getAttribute("src")).toBe(
      "/api/preview/tok-3/reports/a.html?v=2026-12-25T10%3A05%3A00Z",
    );
  });
  expect(preview).toHaveBeenCalledTimes(4);
});

it("renders CurrentInspector directly without shared-context toggle when workspace and readDocument are unavailable", () => {
  const agent = "0190a000-0000-7000-8000-000000000017";
  renderPanel(
    <CurrentSharedContextPanel
      metadata={{ node: "mac-mini", harness: "claude_duet" }}
      conversation={{ agent }}
      mobile={false}
      onClose={vi.fn()}
      inspecting={false}
      onDocument={vi.fn()}
      onInspect={vi.fn()}
    />,
  );

  expect(screen.getByTestId("shared-inspector")).toBeTruthy();
  expect(screen.getByText("Claude Duet")).toBeTruthy();
  expect(screen.getByText("mac-mini")).toBeTruthy();
  expect(screen.queryByTestId("open-inspector")).toBeNull();
  expect(screen.queryByRole("button", { name: /Inspector/i })).toBeNull();
  expect(screen.queryByTestId("path-bar")).toBeNull();
  expect(screen.queryByTestId("document-failure")).toBeNull();
  expect(screen.queryByText(/This file can't be shown here/i)).toBeNull();
});

function createFileTabWorkspace(agent: AgentUuid) {
  const modified_at = "2026-12-13T08:00:00Z";
  const root = { kind: "workspace", path: "", agent_id: null } as const;
  const entries = [
    { path: "image.png", name: "image.png", kind: "file", size: 5, modified_at },
    { path: "other.png", name: "other.png", kind: "file", size: 5, modified_at },
  ] as const;
  const workspace: NonNullable<LiveContinuationView["workspace"]> = {
    preview: vi.fn(),
    list: () => Promise.resolve({ path: "", root, parent: null, truncated: false, entries: [...entries] }),
    content: (path) => {
      const clean = path.replace(/^\.\//, "").split("#", 1)[0];
      return Promise.resolve({
        path: clean,
        root,
        name: clean,
        extension: ".png",
        size: 5,
        binary: true,
        content: "",
        modified_at,
      });
    },
    url: (path: string) => `/media?path=${encodeURIComponent(path)}`,
  };
  const readDocument: NonNullable<LiveContinuationView["readDocument"]> = () => Promise.resolve({
    modified_at,
    content: "# Shared notes\n[Open image](./image.png)",
  });
  return { agent, workspace, readDocument };
}

function StatefulTabsPanel({ agent }: { agent: AgentUuid }) {
  const [byAgent, setByAgent] = useState<Record<string, {
    active?: LiveContinuationView["workspaceFile"];
    tabs: NonNullable<LiveContinuationView["workspaceTabs"]>;
  }>>({});
  const state = byAgent[agent] ?? { tabs: [] };
  const setup = createFileTabWorkspace(agent);
  return (
    <CurrentSharedContextPanel
      metadata={{ node: "mini", harness: "codex" }}
      conversation={{
        agent,
        workspace: setup.workspace,
        readDocument: setup.readDocument,
        workspaceFile: state.active,
        workspaceTabs: state.tabs,
        openWorkspaceFile: (path, lineRange, sourceItemId, via) => {
          setByAgent((old) => {
            const current = old[agent] ?? { tabs: [] };
            const next = path ? { path, lineRange, sourceItemId, via } : undefined;
            const tabs = next
              ? [...current.tabs.filter((tab) => tab.path !== next.path), next]
              : current.tabs;
            return { ...old, [agent]: { active: next, tabs } };
          });
        },
        closeWorkspaceTab: (file) => {
          setByAgent((old) => {
            const current = old[agent] ?? { tabs: [] };
            const tabs = current.tabs.filter((tab) => tab !== file);
            const active = current.active === file ? tabs.at(-1) : current.active;
            return { ...old, [agent]: { active, tabs } };
          });
        },
      }}
      mobile={false}
      inspecting={false}
      onDocument={vi.fn()}
      onClose={vi.fn()}
      onInspect={vi.fn()}
    />
  );
}

it("keeps Files return state isolated per agent across agent switches", async () => {
  const secondAgent: AgentUuid = "0190a000-0000-7000-8000-000000000008";
  const { rerender } = renderPanel(<StatefulTabsPanel agent={AGENT} />);
  fireEvent.click(screen.getByRole("tab", { name: "Files" }));
  fireEvent.click(await screen.findByRole("button", { name: "image.png" }));

  rerender(<StatefulTabsPanel agent={secondAgent} />);
  expect(screen.getByRole("tab", { name: "Shared context", selected: true })).toBeTruthy();
  expect(screen.getByTestId("file-tree").parentElement?.hasAttribute("hidden")).toBe(true);

  rerender(<StatefulTabsPanel agent={AGENT} />);
  expect(screen.getByRole("tab", { name: "image.png", selected: true })).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Close image.png" }));
  expect(screen.getByRole("tab", { name: "Files", selected: true })).toBeTruthy();
});

it("keeps the tree beside files picked in the panel and folds it away for a file named in the conversation", async () => {
  const openWorkspaceFile = vi.fn();
  const { workspace } = createFileTabWorkspace(AGENT);
  const current = { agent: AGENT, workspace, openWorkspaceFile } as unknown as LiveContinuationView;
  renderPanel(
    <>
      <LiveChatViewProvider value={{ continuation: current } as ComponentProps<typeof LiveChatViewProvider>["value"]}>
        <ItemView item={{ item_id: "1.0", kind: "assistant_message", payload: "[Read report](./report.md)" } as BackendTimelineItem} />
      </LiveChatViewProvider>
      <StatefulTabsPanel agent={AGENT} />
    </>,
  );
  const folded = () => screen.getByTestId("file-tree").parentElement?.hasAttribute("hidden");
  fireEvent.click(screen.getByRole("tab", { name: "Files" }));
  fireEvent.click(await screen.findByRole("button", { name: "image.png" }));
  expect(folded()).toBe(false);
  fireEvent.click(screen.getByRole("button", { name: "other.png" }));
  expect(folded()).toBe(false);
  fireEvent.click(screen.getByRole("tab", { name: "Shared context" }));
  fireEvent.click(screen.getByRole("tab", { name: "image.png" }));
  expect(folded()).toBe(false);

  fireEvent.click(await screen.findByRole("link", { name: "Read report" }));
  expect(openWorkspaceFile).toHaveBeenCalledOnce();
  expect(folded()).toBe(true);
  fireEvent.click(screen.getByRole("tab", { name: "other.png" }));
  expect(folded()).toBe(true);
});

it("offers the previewed file as a plain download link", async () => {
  const modified_at = "2026-12-13T08:00:00Z";
  const root = { kind: "workspace", path: "", agent_id: null } as const;
  const deepPath = "packages/frontend/components/context/shared-context-panel.tsx";
  const loadFile = vi.fn(() => "/media?path=report");
  const workspace: NonNullable<LiveContinuationView["workspace"]> = {
    preview: vi.fn(),
    list: (path) => Promise.resolve({
      path: path ?? "",
      root,
      parent: path ? "" : null,
      truncated: false,
      entries: path === "packages"
        ? [{ path: "packages/frontend", name: "frontend", kind: "dir", size: null, modified_at }]
        : [{ path: deepPath, name: "shared-context-panel.tsx", kind: "file", size: 42, modified_at }],
    }),
    content: () => Promise.resolve({
      path: deepPath,
      root,
      name: "shared-context-panel.tsx",
      extension: ".tsx",
      size: 42,
      binary: false,
      content: "export const ok = true;\n",
      modified_at,
    }),
    url: loadFile,
  };
  function DeepPanel() {
    const [active, setActive] = useState<LiveContinuationView["workspaceFile"]>();
    const [tabs, setTabs] = useState<NonNullable<LiveContinuationView["workspaceTabs"]>>([]);
    return (
      <CurrentSharedContextPanel
        metadata={{ node: "mini", harness: "codex" }}
        conversation={{
          agent: AGENT,
          workspace,
          readDocument: emptyDocument,
          workspaceFile: active,
          workspaceTabs: tabs,
          openWorkspaceFile: (path, lineRange, sourceItemId, via) => {
            const next = path ? { path, lineRange, sourceItemId, via } : undefined;
            setActive(next);
            if (next) setTabs((old) => [...old.filter((tab) => tab.path !== next.path), next]);
          },
          closeWorkspaceTab: (file) => {
            setTabs((old) => old.filter((tab) => tab !== file));
            setActive(undefined);
          },
        }}
        mobile={false}
        inspecting={false}
        onDocument={vi.fn()}
        onClose={vi.fn()}
        onInspect={vi.fn()}
      />
    );
  }
  renderPanel(<DeepPanel />);
  fireEvent.click(screen.getByRole("tab", { name: "Files" }));
  fireEvent.click(await screen.findByRole("button", { name: "shared-context-panel.tsx" }));
  const downloadButton = await screen.findByTestId("file-download-button");
  expect(screen.getByTestId("path-bar").contains(downloadButton)).toBe(true);
  expect(downloadButton.getAttribute("aria-label")).toBe("Download file");
  // A plain download link: the browser fetches the file and shows its own progress.
  expect(downloadButton.tagName).toBe("A");
  expect(downloadButton.getAttribute("href")).toBe("/media?path=report&download=1");
  expect(downloadButton.getAttribute("download")).toBe("shared-context-panel.tsx");
});

it("exits the Files tab back to to_user.md when documentFocusToken increments", async () => {
  const modified_at = "2026-12-13T08:00:00Z";
  const root = { kind: "workspace", path: "", agent_id: null } as const;
  const workspace: NonNullable<LiveContinuationView["workspace"]> = {
    preview: vi.fn(),
    list: () => Promise.resolve({ path: "", root, parent: null, truncated: false, entries: [] }),
    content: vi.fn(),
    url: (path: string) => `/media?path=${encodeURIComponent(path)}`,
  };
  const readDocument: NonNullable<LiveContinuationView["readDocument"]> = () =>
    Promise.resolve({ content: "# Shared home", modified_at });
  const view = renderPanel(
    <CurrentSharedContextPanel
      metadata={{ node: "mini", harness: "codex" }}
      conversation={{ agent: AGENT, workspace, readDocument, openWorkspaceFile: vi.fn() }}
      mobile={false}
      inspecting={false}
      onDocument={vi.fn()}
      onClose={vi.fn()}
      onInspect={vi.fn()}
      documentFocusToken={0}
    />,
  );
  expect(await screen.findByRole("heading", { name: "Shared home" })).toBeTruthy();
  expect(screen.getByRole("complementary", { name: "Workbench" })).toBeTruthy();
  fireEvent.click(screen.getByRole("tab", { name: "Files" }));
  expect((await screen.findByTestId("files-empty-state")).textContent).toBe("Select a file to view");
  view.rerender(
    <CurrentSharedContextPanel
      metadata={{ node: "mini", harness: "codex" }}
      conversation={{ agent: AGENT, workspace, readDocument, openWorkspaceFile: vi.fn() }}
      mobile={false}
      inspecting={false}
      onDocument={vi.fn()}
      onClose={vi.fn()}
      onInspect={vi.fn()}
      documentFocusToken={1}
    />,
  );
  expect(await screen.findByRole("heading", { name: "Shared home" })).toBeTruthy();
});

it("opens home-rooted directory links, strips root prefix in path bar, switches file tree root, and falls back on file_is_directory", async () => {
  const modified_at = "2026-12-25T16:00:00Z";
  const homeRoot = { kind: "home", path: "/Users/demo", agent_id: null } as const;
  const workspace: NonNullable<LiveContinuationView["workspace"]> = {
    preview: vi.fn(),
    url: (path) => `/api/agents/${AGENT}/files/media?path=${encodeURIComponent(path)}`,
    content: (path) => {
      if (path === "~/project/docs") {
        return Promise.reject(new ApiError(400, "Directories cannot be opened as a file.", { code: "file_is_directory" }));
      }
      return Promise.resolve({
        path,
        root: homeRoot,
        name: "guide.md",
        extension: ".md",
        size: 12,
        binary: false,
        content: "# Guide body",
        modified_at,
      });
    },
    list: (path) => {
      const clean = (path ?? "").replace(/\/+$/, "");
      if (clean === "/Users/demo") {
        return Promise.resolve({
          path: "/Users/demo",
          root: homeRoot,
          parent: "/Users",
          truncated: false,
          entries: [{ path: "/Users/demo/project", name: "project", kind: "dir", size: null, modified_at }],
        });
      }
      if (clean === "/Users/demo/project") {
        return Promise.resolve({
          path: "/Users/demo/project",
          root: homeRoot,
          parent: "/Users/demo",
          truncated: false,
          entries: [{ path: "/Users/demo/project/docs", name: "docs", kind: "dir", size: null, modified_at }],
        });
      }
      return Promise.resolve({
        path: "/Users/demo/project/docs",
        root: homeRoot,
        parent: "/Users/demo/project",
        truncated: false,
        entries: [{ path: "/Users/demo/project/docs/guide.md", name: "guide.md", kind: "file", size: 12, modified_at }],
      });
    },
  };
  const readDocument: NonNullable<LiveContinuationView["readDocument"]> = () => Promise.resolve({
    content: "# Home\n[Docs](~/project/docs)",
    modified_at,
  });

  function Panel() {
    const [active, setActive] = useState<LiveContinuationView["workspaceFile"]>();
    const [tabs, setTabs] = useState<NonNullable<LiveContinuationView["workspaceTabs"]>>([]);
    return (
      <CurrentSharedContextPanel
        metadata={{ node: "mini", harness: "codex" }}
        conversation={{
          agent: AGENT,
          workspace,
          readDocument,
          workspaceFile: active,
          workspaceTabs: tabs,
          openWorkspaceFile: (path, lineRange, sourceItemId, via, kind) => {
            const next = path ? { path, lineRange, sourceItemId, via, kind } : undefined;
            setActive(next);
            if (next) setTabs((old) => [...old.filter((t) => t.path !== path), next]);
          },
          closeWorkspaceTab: (file) => {
            setTabs((old) => old.filter((t) => t !== file));
            setActive(undefined);
          },
        }}
        mobile={false}
        inspecting={false}
        onDocument={vi.fn()}
        onClose={vi.fn()}
        onInspect={vi.fn()}
      />
    );
  }

  renderPanel(<Panel />);
  fireEvent.click(await screen.findByRole("link", { name: "Docs" }));

  // Smoothly switches to directory view without error, hides Download button, and switches tree root to ~.
  expect(await screen.findByTestId("workspace-dir-view")).toBeTruthy();
  expect(await screen.findByRole("listitem")).toBeTruthy();
  expect(screen.queryByTestId("file-download-button")).toBeNull();
  const pathBar = screen.getByTestId("path-bar");
  expect(pathBar.textContent).toContain("~");
  expect(pathBar.textContent).toContain("project");
  expect(pathBar.textContent).toContain("docs");
  expect(pathBar.textContent).not.toContain("/Users/demo");
  fireEvent.click(screen.getByRole("button", { name: "Show file tree" }));
  const fileTree = screen.getByTestId("file-tree");
  expect((await within(fileTree).findByTestId("file-tree-root-label")).textContent).toBe("~");
  expect(await within(fileTree).findByRole("button", { name: "project" })).toBeTruthy();
  const docsButton = await within(fileTree).findByRole("button", { name: "docs" });
  expect(docsButton.closest('[role="treeitem"]')?.getAttribute("aria-selected")).toBe("true");

  // Clicking a file in the directory listing opens it while keeping the ~ tree rooted.
  fireEvent.click(within(screen.getByTestId("workspace-dir-view")).getByRole("button", { name: /guide\.md/ }));
  expect(await screen.findByRole("heading", { name: "Guide body" })).toBeTruthy();
  expect(screen.getByTestId("file-tree-root-label").textContent).toBe("~");
  expect(screen.getByTestId("file-download-button")).toBeTruthy();
});

it("navigates from a top-level workspace folder via .. to ./ with a Workspace tab and valid history.state", async () => {
  const modified_at = "2026-12-25T16:00:00Z";
  const workspaceRoot = { kind: "workspace", path: "", agent_id: null } as const;
  const workspace: NonNullable<LiveContinuationView["workspace"]> = {
    preview: vi.fn(),
    url: (path: string) => `/media?path=${encodeURIComponent(path)}`,
    content: () => Promise.reject(new Error("should not call content for directories")),
    list: (path) => {
      const clean = (path ?? "").replace(/^\.\//, "").replace(/\/+$/, "");
      if (clean === "src") {
        return Promise.resolve({
          path: "src",
          root: workspaceRoot,
          parent: "",
          truncated: false,
          entries: [{ path: "src/app.py", name: "app.py", kind: "file", size: 42, modified_at }],
        });
      }
      return Promise.resolve({
        path: "",
        root: workspaceRoot,
        parent: null,
        truncated: false,
        entries: [{ path: "src", name: "src", kind: "dir", size: null, modified_at }],
      });
    },
  };
  const openSpy = vi.fn();
  const scope = `${AGENT}:mini`;

  function Panel() {
    const [active, setActive] = useState<LiveContinuationView["workspaceFile"]>({ path: "src/", kind: "dir" });
    const [tabs, setTabs] = useState<NonNullable<LiveContinuationView["workspaceTabs"]>>([{ path: "src/", kind: "dir" }]);
    return (
      <CurrentSharedContextPanel
        metadata={{ node: "mini", harness: "codex" }}
        conversation={{
          agent: AGENT,
          workspace,
          readDocument: emptyDocument,
          workspaceFile: active,
          workspaceTabs: tabs,
          openWorkspaceFile: (path, lineRange, sourceItemId, via, kind) => {
            openSpy(path, lineRange, sourceItemId, via, kind);
            const next = path ? { path, lineRange, sourceItemId, via, kind } : undefined;
            setActive(next);
            if (next) {
              setTabs((old) => [...old.filter((t) => t.path !== path), next]);
              window.history.pushState(
                withWorkspaceFileHistoryState(window.history.state, {
                  scope,
                  path: next.path,
                  ...(next.kind === "dir" ? { kind: "dir" as const } : {}),
                }),
                "",
                window.location.href,
              );
            }
          },
          closeWorkspaceTab: (file) => {
            setTabs((old) => old.filter((t) => t !== file));
            setActive(undefined);
          },
        }}
        mobile={false}
        inspecting={false}
        onDocument={vi.fn()}
        onClose={vi.fn()}
        onInspect={vi.fn()}
      />
    );
  }

  renderPanel(<Panel />);
  const parentRow = await screen.findByTestId("dir-parent-row");
  fireEvent.click(parentRow);

  expect(openSpy).toHaveBeenLastCalledWith("./", undefined, undefined, undefined, "dir");
  expect(await screen.findByRole("tab", { name: "Workspace" })).toBeTruthy();
  expect(screen.queryByTestId("dir-parent-row")).toBeNull();
  expect(readWorkspaceFileHistoryState(window.history.state)).toEqual({
    scope,
    path: "./",
    kind: "dir",
  });
});
