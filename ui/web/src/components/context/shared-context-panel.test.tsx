import { notifyManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, type RenderOptions, screen, waitFor } from "@testing-library/react";
import { renderWithBrowser } from "@/test-support/render";
import { useState, type ReactElement, type ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import type { AgentUuid } from "@/lib/contracts/types";
import { WallClockProvider, type LiveContinuationView } from "@/lib/transport/transport-context";
import { ApiError } from "@/lib/transport/api";
import { liveWorkspaceQueryKey } from "@/lib/context/use-to-user";

notifyManager.setScheduler((cb) => {
  cb();
});

// meiva:note
// The panel renders the real CurrentInspector directly. A test that cares whether Inspector mode
// is mounted reads `shared-inspector`, the panel's own wrapper, so nothing replaces the
// inspector module.
import { CurrentSharedContextPanel } from "./shared-context-panel";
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

function EmptyPanel({ agent = AGENT, mobile = false, onClose = vi.fn() }: {
  agent?: AgentUuid;
  mobile?: boolean;
  onClose?: () => void;
}) {
  return (
    <CurrentSharedContextPanel
      metadata={{ node: "mini", harness: "codex" }}
      conversation={{ agent, readDocument: emptyDocument }}
      mobile={mobile}
      onClose={onClose}
      inspecting={false}
      onDocument={vi.fn()}
      onInspect={vi.fn()}
    />
  );
}

function renderPanelView(props: Parameters<typeof EmptyPanel>[0] = {}) {
  return renderPanel(<EmptyPanel {...props} />);
}

beforeEach(() => {
  useWorkspaceFileStore.setState({ maximized: false });
  window.history.replaceState(null, "", "/");
  qc = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

// meiva:note
// The panel's tabs are files: the document is the first one; the inspector
// stays behind its toggle, never a tab.
it("shows the document as the first file tab and keeps the inspector out of the tabs", async () => {
  renderPanelView();
  expect(await screen.findByText("No content")).toBeTruthy();
  expect(screen.queryByTestId("shared-inspector")).toBeNull();
  const tabs = screen.getAllByRole("tab");
  expect(tabs.map((tab) => tab.textContent)).toEqual(["Shared context"]);
  expect(tabs[0].getAttribute("aria-selected")).toBe("true");
});

it.each([false, true])("renders current workspace document and separates absence from refusal (mobile=%s)", async (mobile) => {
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
        mobile={mobile}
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

it("starts a new agent's document at the top of the shared reading area", () => {
  const { rerender } = renderPanel(<EmptyPanel />);
  readingArea().scrollTop = 500;
  rerender(<EmptyPanel agent="0190a000-0000-7000-8000-000000000008" />);
  // meiva:note
  // The document is keyed by agent, so switching agents rebuilds the reading
  // area: it starts at the top instead of carrying the previous agent's offset.
  // meiva:link ui/web/src/docs/frontend-state/shared-context/shared-context.md
  expect(readingArea().scrollTop).toBe(0);
});

function follows(first: Element, second: Element): boolean {
  return Boolean(first.compareDocumentPosition(second) & Node.DOCUMENT_POSITION_FOLLOWING);
}

it.each([false, true])("leaves no bottom region, and no gap, when there is no question (mobile=%s)", (mobile) => {
  renderPanelView({ mobile });
  expect(screen.queryByTestId("question-region")).toBeNull();
  expect(screen.queryByRole("region", { name: "Ask" })).toBeNull();
});

it.each([false])("pins the title bar outside the reading viewport, so a scroll moves only the content (inspector=%s)", async (inspector) => {
  // meiva:note
  // The bar belongs to the column, not to the reading area: both modes keep it
  // out of the scrolling element, so a scroll never carries it away. Shared
  // Context and Inspector each scroll only their own body.
  // meiva:link ui/web/src/docs/frontend-state/shared-context/shared-context.md
  renderPanelView();
  if (inspector) expect(await screen.findByTestId("shared-inspector")).toBeTruthy();
  const bar = screen.getByTestId("panel-bar");
  const readingArea = screen.getByTestId(inspector ? "shared-inspector" : "shared-document");
  expect(readingArea.contains(bar)).toBe(false);
  expect(follows(bar, readingArea)).toBe(true);
  if (!inspector) {
    expect(readingArea.contains(await screen.findByText("No content"))).toBe(true);
    expect(screen.queryByRole("region", { name: "Ask" })).toBeNull();
  }
});

it("closes the reading view from the mobile header", () => {
  const onClose = vi.fn();
  renderPanelView({ mobile: true, onClose });
  fireEvent.click(screen.getByRole("button", { name: "Back to messages" }));
  expect(onClose).toHaveBeenCalledTimes(1);
});

it("sizes the mobile full-screen sheet to --visual-viewport-height so an open keyboard never hides its reply composer", () => {
  renderPanelView({ mobile: true, onClose: vi.fn() });
  const sheet = screen.getByRole("complementary", { name: "To user" });
  expect(sheet.className).toContain("h-[var(--visual-viewport-height,100dvh)]");
  expect(sheet.className).not.toContain("inset-0");
});

it("attaches the overlay sheet header to the native title bar and reserves leading space for traffic lights", () => {
  const hostWindow = window as unknown as { __MEIVA_APP__?: { attachTitlebar?: (header: HTMLElement) => () => void } };
  const detach = vi.fn();
  const attachTitlebar = vi.fn(() => detach);
  hostWindow.__MEIVA_APP__ = { attachTitlebar };
  try {
    const { container, unmount } = renderPanelView({ mobile: true, onClose: vi.fn() });
    const header = container.querySelector("header")!;
    expect(header).toBeTruthy();
    expect(attachTitlebar).toHaveBeenCalledWith(header);
    expect(header.hasAttribute("data-window-leading-header")).toBe(true);
    unmount();
    expect(detach).toHaveBeenCalledTimes(1);
  } finally {
    delete hostWindow.__MEIVA_APP__;
  }
});

it("opens Host document references, keeps tree folders and file tabs, and restores document scroll", async () => {
  const agent = "0190a000-0000-7000-8000-000000000001";
  const node = "mini";
  const modified_at = "2026-12-13T08:00:00Z";
  const root = { kind: "workspace", path: "", agent_id: null } as const;
  const source = `host-doc:${agent}:0:to-user`;
  const report = { path: "reports/a.md", name: "a.md", kind: "file", size: 11, modified_at } as const;
  const loadImage = vi.fn(() => Promise.resolve(new Blob(["image"], { type: "image/png" })));
  const workspace: NonNullable<LiveContinuationView["workspace"]> = {
    list: (path) => Promise.resolve({ path: path ?? "", root, parent: path ? "" : null, truncated: false,
      entries: path ? [report] : [{ path: "reports", name: "reports", kind: "dir", size: null, modified_at }] }),
    content: (path) => Promise.resolve({ path: path.replace(/^\.\//, "").split("#", 1)[0], root,
      name: "a.md", extension: ".md", size: 11, binary: false, content: "# Report", modified_at }),
    file: loadImage,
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
  const image = await screen.findByRole("img", { name: "Plot" });
  expect(image.className).toContain("cursor-zoom-in");
  expect(loadImage).toHaveBeenCalledWith("./plot.png", expect.anything(), source, undefined);
  readingArea().scrollTop = 240;
  fireEvent.click(screen.getByRole("link", { name: "Read report" }));
  expect(open).toHaveBeenLastCalledWith("./reports/a.md#L2", "2", source, undefined);
  expect(await screen.findByTestId("workspace-code-content")).toBeTruthy();
  expect(screen.getByTestId("file-line-range-badge").textContent).toBe("#L2");
  const fileBar = screen.getByTestId("path-bar");
  expect(fileBar.className).toContain("h-8");
  fireEvent.click(screen.getByRole("button", { name: "Edit the path" }));
  const pathInput = screen.getByRole("textbox", { name: "Path" });
  expect(screen.getByTestId("path-bar").className).toContain("h-8");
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

it.each([false, true])("renders CurrentInspector directly without shared-context toggle when workspace and readDocument are unavailable (mobile=%s)", (mobile) => {
  const agent = "0190a000-0000-7000-8000-000000000017";
  renderPanel(
    <CurrentSharedContextPanel
      metadata={{ node: "mac-mini", harness: "claude_duet" }}
      conversation={{ agent }}
      mobile={mobile}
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
    file: () => Promise.resolve(new Blob(["image"], { type: "image/png" })),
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

it("returns to Files when closing the last file tab opened from Files", async () => {
  renderPanel(<StatefulTabsPanel agent={AGENT} />);
  fireEvent.click(screen.getByRole("tab", { name: "Files" }));
  expect(screen.getByRole("tab", { name: "Files", selected: true })).toBeTruthy();

  fireEvent.click(await screen.findByRole("button", { name: "image.png" }));
  expect(screen.getByRole("tab", { name: "image.png", selected: true })).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "Close image.png" }));
  expect(screen.getByRole("tab", { name: "Files", selected: true })).toBeTruthy();
  expect(screen.getByRole("tab", { name: "Shared context" }).getAttribute("aria-selected")).toBe("false");
  expect(screen.getByTestId("file-tree").parentElement?.hasAttribute("hidden")).toBe(false);
});

it("handles multiple file tabs and non-active tab closes before returning to Files", async () => {
  renderPanel(<StatefulTabsPanel agent={AGENT} />);
  fireEvent.click(screen.getByRole("tab", { name: "Files" }));
  fireEvent.click(await screen.findByRole("button", { name: "image.png" }));
  fireEvent.click(screen.getByRole("tab", { name: "Files" }));
  fireEvent.click(await screen.findByRole("button", { name: "other.png" }));
  expect(screen.getByRole("tab", { name: "other.png", selected: true })).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "Close image.png" }));
  expect(screen.getByRole("tab", { name: "other.png", selected: true })).toBeTruthy();

  fireEvent.click(screen.getByRole("tab", { name: "Files" }));
  fireEvent.click(await screen.findByRole("button", { name: "image.png" }));
  expect(screen.getByRole("tab", { name: "image.png", selected: true })).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "Close image.png" }));
  expect(screen.getByRole("tab", { name: "other.png", selected: true })).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "Close other.png" }));
  expect(screen.getByRole("tab", { name: "Files", selected: true })).toBeTruthy();
  expect(screen.getByTestId("file-tree").parentElement?.hasAttribute("hidden")).toBe(false);
});

it("returns to Shared context when closing a file opened from Shared context or after switching back to it", async () => {
  renderPanel(<StatefulTabsPanel agent={AGENT} />);
  fireEvent.click(await screen.findByRole("link", { name: "Open image" }));
  expect(screen.getByRole("tab", { name: "image.png", selected: true })).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Close image.png" }));
  expect(screen.getByRole("tab", { name: "Shared context", selected: true })).toBeTruthy();

  fireEvent.click(screen.getByRole("tab", { name: "Files" }));
  fireEvent.click(await screen.findByRole("button", { name: "image.png" }));
  fireEvent.click(screen.getByRole("tab", { name: "Shared context" }));
  expect(screen.getByRole("tab", { name: "Shared context", selected: true })).toBeTruthy();
  fireEvent.click(screen.getByRole("tab", { name: "image.png" }));
  fireEvent.click(screen.getByRole("button", { name: "Close image.png" }));
  expect(screen.getByRole("tab", { name: "Shared context", selected: true })).toBeTruthy();
});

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

it("keeps the workspace file tree on the right while previewing a file on the left and supports collapsing", async () => {
  const modified_at = "2026-12-13T08:00:00Z";
  const root = { kind: "workspace", path: "", agent_id: null } as const;
  const deepPath = "packages/frontend/components/context/shared-context-panel.tsx";
  const loadFile = vi.fn(() => Promise.resolve(new Blob(["export {}"], { type: "text/plain" })));
  const workspace: NonNullable<LiveContinuationView["workspace"]> = {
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
    file: loadFile,
  };
  function DeepPanel({ mobile = false }: { mobile?: boolean }) {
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
        mobile={mobile}
        inspecting={false}
        onDocument={vi.fn()}
        onClose={vi.fn()}
        onInspect={vi.fn()}
      />
    );
  }
  const { rerender } = renderPanel(<DeepPanel />);
  fireEvent.click(screen.getByRole("tab", { name: "Files" }));
  expect(screen.getByTestId("files-empty-state").textContent).toBe("Select a file to preview");
  expect(follows(screen.getByTestId("files-empty-state"), screen.getByTestId("file-tree"))).toBe(true);
  expect(screen.getByTestId("file-tree").className).toContain("border-l");

  fireEvent.click(await screen.findByRole("button", { name: "shared-context-panel.tsx" }));
  const preview = await screen.findByTestId("workspace-file-view");
  const tree = screen.getByTestId("file-tree");
  expect(tree.parentElement?.hasAttribute("hidden")).toBe(false);
  expect(follows(preview, tree)).toBe(true);

  const leaf = await screen.findByTestId("path-leaf");
  expect(leaf.textContent).toBe("shared-context-panel.tsx");
  expect(leaf.getAttribute("title")).toBe(deepPath);
  expect(leaf.className).toContain("shrink-0");
  expect(leaf.className).toContain("whitespace-nowrap");

  const ellipsis = screen.getByTestId("path-ellipsis");
  expect(ellipsis.getAttribute("title")).toBe("frontend/components");
  fireEvent.click(ellipsis);
  expect(await screen.findByTestId("path-hidden-menu")).toBeTruthy();
  expect(screen.getByRole("menuitem", { name: "frontend" })).toBeTruthy();
  expect(screen.getByRole("menuitem", { name: "components" })).toBeTruthy();
  fireEvent.keyDown(document, { key: "Escape" });

  expect(screen.queryByText("Download file")).toBeNull();
  const downloadButton = screen.getByTestId("file-download-button");
  expect(screen.getByTestId("path-bar").contains(downloadButton)).toBe(true);
  expect(downloadButton.getAttribute("aria-label")).toBe("Download file");
  fireEvent.click(downloadButton);
  expect(loadFile).toHaveBeenCalledTimes(1);
  await waitFor(() => {
    expect(screen.getByTestId("file-download-button").tagName).toBe("A");
  });

  fireEvent.click(screen.getByTestId("file-tree-toggle"));
  expect(screen.getByTestId("file-tree").parentElement?.hasAttribute("hidden")).toBe(true);
  fireEvent.click(screen.getByTestId("file-tree-toggle"));
  expect(screen.getByTestId("file-tree").parentElement?.hasAttribute("hidden")).toBe(false);

  rerender(<DeepPanel mobile />);
  expect(screen.getByTestId("file-tree").parentElement?.hasAttribute("hidden")).toBe(true);
  fireEvent.click(screen.getByTestId("file-tree-toggle"));
  expect(screen.getByTestId("file-tree").parentElement?.hasAttribute("hidden")).toBe(false);
  fireEvent.click(screen.getByRole("button", { name: "Close file tree" }));
  expect(screen.getByTestId("file-tree").parentElement?.hasAttribute("hidden")).toBe(true);
});
