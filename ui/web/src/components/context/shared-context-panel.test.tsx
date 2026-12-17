import { notifyManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, type RenderOptions, screen, waitFor } from "@testing-library/react";
import { renderWithBrowser } from "@/test-support/render";
import { useState, type ReactElement, type ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { USER_SETTING_DEFAULTS } from "@/lib/contracts/types";
import { ApiProvider, WallClockProvider, type LiveContinuationView } from "@/lib/transport/transport-context";
import { ApiError } from "@/lib/transport/api";
import { liveWorkspaceQueryKey, type useToUser } from "@/lib/context/use-to-user";

notifyManager.setScheduler((cb) => {
  cb();
});

// meiva:note
// The panel renders the real InspectorPanel directly. A test that cares whether Inspector mode
// is mounted reads `shared-inspector`, the panel's own wrapper, so nothing replaces the
// inspector module.
import { CurrentSharedContextPanel, SharedContextPanel } from "./shared-context-panel";
import { useWorkspaceFileStore } from "@/lib/context/workspace-file-store";

import { resetTransport, transport } from "@/test-support/fake-api";
import { resetStreamHandlers, TestStreamProvider } from "@/test-support/fake-stream";
beforeEach(() => {
  resetTransport();
});

let qc: QueryClient;

// meiva:note
// Inspector reads time from the same clock owner as the rest of the page.
function PanelWrapper({ children }: { children: ReactNode }) {
  return (
    <WallClockProvider wallNow={() => Date.now()}>
      <QueryClientProvider client={qc}>
        <TestStreamProvider>{children}</TestStreamProvider>
      </QueryClientProvider>
    </WallClockProvider>
  );
}

function renderPanel(ui: ReactElement, options?: RenderOptions) {
  return renderWithBrowser(ui, { wrapper: PanelWrapper, ...options });
}

const snapshot = {
  set inspectorOpen(open: boolean) {
    act(() => {
      qc.setQueryData<Record<string, unknown>>(["user-settings"], (old) => ({
        ...(old ?? USER_SETTING_DEFAULTS),
        "display.inspector_open": open,
      }));
    });
  },
};

type DocumentQuery = ReturnType<typeof useToUser>;

function documentQuery(): DocumentQuery {
  return {
    data: undefined,
    isError: false,
    isFetching: false,
    refetch: vi.fn(),
  } as unknown as DocumentQuery;
}

function renderPanelView({ mobile = false, frozenChat = false, onClose = vi.fn(), onCollapse }: {
  mobile?: boolean;
  frozenChat?: boolean;
  onClose?: () => void;
  onCollapse?: () => void;
} = {}) {
  return renderPanel(
    <ApiProvider api={transport} frozenChat={frozenChat}>
      <SharedContextPanel
        agentId={7}
        document={documentQuery()}
        mobile={mobile}
        onClose={onClose}
        onCollapse={onCollapse}
      />
    </ApiProvider>,
  );
}

beforeEach(() => {
  useWorkspaceFileStore.setState({ activeFile: null, tabs: {}, maximized: false });
  window.history.replaceState(null, "", "/?agent_id=7");
  qc = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  qc.setQueryData(["user-settings"], { ...USER_SETTING_DEFAULTS, "display.inspector_open": false });
  transport.getSettings.mockImplementation(() => new Promise(() => undefined));
  transport.putSetting.mockImplementation(() => new Promise(() => undefined));
  transport.getToUser.mockImplementation(() => new Promise(() => undefined));
  transport.getAgentRoster.mockResolvedValue({ agents: [], ancestors: [] });
  transport.getAgentInspectLive.mockImplementation(() => new Promise(() => undefined));
  transport.getAgentInspectStatistics.mockImplementation(() => new Promise(() => undefined));
});

afterEach(() => {
  cleanup();
  resetStreamHandlers();
  vi.restoreAllMocks();
});

// meiva:note
// The panel's tabs are files (user ruling 2026-11-20): the document is the first one; the inspector
// stays behind its toggle, never a tab.
it("shows the document as the first file tab and keeps the inspector out of the tabs", () => {
  renderPanelView();
  expect(screen.getByText("No content")).toBeTruthy();
  expect(screen.queryByTestId("shared-inspector")).toBeNull();
  const tabs = screen.getAllByRole("tab");
  expect(tabs.map((tab) => tab.textContent)).toEqual(["Shared context"]);
  expect(tabs[0].getAttribute("aria-selected")).toBe("true");
});

it.each([false, true])("renders current workspace document and separates absence from refusal (mobile=%s)", async (mobile) => {
  const agent = "0190a000-0000-7000-8000-000000000001";
  const generation = 3;
  const node = "mini";
  const readDocument = vi.fn<NonNullable<LiveContinuationView["readDocument"]>>(() => Promise.resolve(
    { content: "# Current work\n[Private](/private/notes.md)", modified_at: "2026-12-13T08:00:00Z" },
  ));
  function CurrentPanel() {
    return (
      <CurrentSharedContextPanel
        metadata={{ node, harness: "codex" }}
        conversation={{ agent, generation, readDocument }}
        mobile={mobile}
        onClose={vi.fn()}
        inspecting={false}
        onDocument={vi.fn()}
        onInspect={vi.fn()}
      />
    );
  }
  renderPanel(<ApiProvider api={transport} frozenChat><CurrentPanel /></ApiProvider>);
  expect(await screen.findByRole("heading", { name: "Current work" })).toBeTruthy();
  expect(screen.queryByRole("link", { name: "Private" })).toBeNull();
  expect(screen.getByTestId("path-bar").textContent).toContain("to_user.md");
  expect(readDocument.mock.calls.map(([kind]) => kind)).toEqual(["to-user"]);
  readDocument.mockRejectedValueOnce(new ApiError(403, "Denied"));
  await act(() => qc.invalidateQueries({ queryKey: [...liveWorkspaceQueryKey(agent, node, generation), "to-user"] }));
  expect(await screen.findByTestId("document-failure")).toBeTruthy();

  readDocument.mockResolvedValueOnce({ content: "## New work", modified_at: "2026-12-13T09:00:00Z" });
  await act(() => qc.invalidateQueries({ queryKey: [...liveWorkspaceQueryKey(agent, node, generation), "to-user"] }));
  expect(await screen.findByRole("heading", { name: "New work" })).toBeTruthy();
  expect(transport.getWorkspaceFile).not.toHaveBeenCalled();
  expect(transport.getToUser).not.toHaveBeenCalled();
});

it("renders WorkspaceFileView when activeFile is set for this agent", async () => {
  transport.getWorkspaceFile.mockResolvedValue({
    path: "src/app.py",
    name: "app.py",
    extension: ".py",
    content: "x = 42\n",
    size: 7,
    binary: false,
    modified_at: "2026-11-07T12:00:00Z",
  });
  useWorkspaceFileStore.getState().openFile({ agentId: 7, path: "src/app.py", lineRange: "1" });

  renderPanelView();

  await waitFor(() => {
    expect(screen.getByTestId("workspace-file-view")).toBeTruthy();
    expect(screen.getByTestId("workspace-code-content")).toBeTruthy();
  });
});

it("keeps the file selected through Inspector toggles and the panel open when files close", async () => {
  const onCollapse = vi.fn();
  renderPanelView({ onCollapse });
  const file = { agentId: 7, path: "notes.md" };
  const secondFile = { agentId: 7, path: "details.md" };

  act(() => useWorkspaceFileStore.getState().openFile(file));
  expect(await screen.findByTestId("workspace-file-view")).toBeTruthy();
  expect(screen.queryByTestId("shared-inspector")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Open inspector" }));
  expect(await screen.findByTestId("shared-inspector")).toBeTruthy();
  expect(useWorkspaceFileStore.getState().activeFile).toEqual(file);
  fireEvent.click(screen.getByRole("button", { name: "Close inspector" }));
  expect(await screen.findByRole("tab", { name: "notes.md", selected: true })).toBeTruthy();

  act(() => useWorkspaceFileStore.getState().openFile(secondFile));
  fireEvent.click(screen.getByRole("button", { name: "Close details.md" }));
  expect(screen.getByRole("tab", { name: "notes.md", selected: true })).toBeTruthy();
  expect(screen.queryByTestId("shared-inspector")).toBeNull();
  expect(onCollapse).not.toHaveBeenCalled();

  fireEvent.click(screen.getByRole("button", { name: "Close notes.md" }));
  expect(screen.getByRole("tab", { name: "Shared context", selected: true })).toBeTruthy();
  expect(screen.queryByTestId("shared-inspector")).toBeNull();
  expect(onCollapse).not.toHaveBeenCalled();
});

it("swaps the body under a bar that stays, instead of laying a sheet over it", async () => {
  // meiva:note
  // The mode owns the panel: the panel bar (which names the mode and carries
  // the pressed magnifier that leaves it) stays as the one control surface, and
  // the body below it is replaced. An overlay that covered the bar left the
  // mode with no visible exit (user report 2026-10-20).
  snapshot.inspectorOpen = true;
  renderPanelView();
  expect(await screen.findByTestId("shared-inspector")).toBeTruthy();
  expect(screen.getByTestId("panel-bar").textContent).toContain("Inspector");
  expect(screen.getByTestId("shared-inspector")).toBeTruthy();
  expect(screen.queryByText("No content")).toBeNull();
  expect(screen.queryByTestId("question-bar")).toBeNull();
});

it("keeps questions out of the right panel and restores reading position across Inspector mode", async () => {
  renderPanelView();
  const body = screen.getByTestId("shared-document").querySelector<HTMLDivElement>('[data-slot="scroll-area-viewport"]')!;
  body.scrollTop = 420;
  fireEvent.click(screen.getByRole("button", { name: "Open inspector" }));
  expect(await screen.findByTestId("shared-inspector")).toBeTruthy();
  expect(screen.queryByTestId("question-region")).toBeNull();
  expect(screen.queryByRole("textbox")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Close inspector" }));
  await screen.findByTestId("shared-document");
  expect(readingArea().scrollTop).toBe(420);
  expect(screen.queryByTestId("question-region")).toBeNull();
});

function readingArea(): HTMLDivElement {
  return screen.getByTestId("shared-document").querySelector<HTMLDivElement>('[data-slot="scroll-area-viewport"]')!;
}

it("preserves each agent's reading position when Inspector opens from elsewhere", async () => {
  const props = { agentId: 7, document: documentQuery(), mobile: false, onClose: vi.fn() };
  const { rerender } = renderPanel(<SharedContextPanel {...props} />);
  readingArea().scrollTop = 420;
  snapshot.inspectorOpen = true;
  expect(await screen.findByTestId("shared-inspector")).toBeTruthy();
  snapshot.inspectorOpen = false;
  expect(readingArea().scrollTop).toBe(420);

  snapshot.inspectorOpen = true;
  rerender(<SharedContextPanel {...props} agentId={8} />);
  snapshot.inspectorOpen = false;
  expect(readingArea().scrollTop).toBe(0);
  readingArea().scrollTop = 80;
  rerender(<SharedContextPanel {...props} />);
  expect(readingArea().scrollTop).toBe(420);
});

it("starts a new agent's document at the top of the shared reading area", () => {
  const props = { agentId: 7, document: documentQuery(), mobile: false, onClose: vi.fn() };
  const { rerender } = renderPanel(<SharedContextPanel {...props} />);
  readingArea().scrollTop = 500;
  rerender(<SharedContextPanel {...props} agentId={8} />);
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
  qc.setQueryData(["user-messages", 7], {
    mode: "prefix",
    seen_id: 0,
    items: [
      {
        id: 1,
        agent_id: 7,
        mode: "prefix",
        source_key: "assistant:message-1:0.0",
        content: "Published summary",
        suggestions: null,
        created_at: "2026-11-07T00:00:00Z",
      },
    ],
  });
  renderPanelView({ mobile });
  expect(screen.queryByTestId("question-region")).toBeNull();
  expect(screen.queryByRole("region", { name: "Ask" })).toBeNull();
  expect(screen.queryByText("Published summary")).toBeNull();
});

it.each([false, true])("pins the title bar outside the reading viewport, so a scroll moves only the content (inspector=%s)", async (inspector) => {
  // meiva:note
  // The bar belongs to the column, not to the reading area: both modes keep it
  // out of the scrolling element, so a scroll never carries it away. Shared
  // Context and Inspector each scroll only their own body.
  // meiva:link ui/web/src/docs/frontend-state/shared-context/shared-context.md
  snapshot.inspectorOpen = inspector;
  renderPanelView();
  if (inspector) expect(await screen.findByTestId("shared-inspector")).toBeTruthy();
  const bar = screen.getByTestId("panel-bar");
  const readingArea = screen.getByTestId(inspector ? "shared-inspector" : "shared-document");
  expect(readingArea.contains(bar)).toBe(false);
  expect(follows(bar, readingArea)).toBe(true);
  if (!inspector) {
    expect(readingArea.contains(screen.getByText("No content"))).toBe(true);
    expect(screen.queryByRole("region", { name: "Ask" })).toBeNull();
  }
});

it("closes the reading view from the mobile header", () => {
  const onClose = vi.fn();
  renderPanelView({ mobile: true, onClose });
  fireEvent.click(screen.getByRole("button", { name: "Back to messages" }));
  expect(onClose).toHaveBeenCalledTimes(1);
});

it("keeps the narrow Inspector toggle beside Back through mode changes", async () => {
  renderPanelView({ mobile: true });
  const back = screen.getByRole("button", { name: "Back to messages" });
  const toggle = screen.getByRole("button", { name: "Open inspector" });
  expect(toggle.parentElement).toBe(back.parentElement);
  expect(screen.queryByRole("button", { name: "Inspect" })).toBeNull();
  const body = readingArea();
  body.scrollTop = 180;
  fireEvent.click(toggle);
  const exit = await screen.findByRole("button", { name: "Close inspector" });
  expect(exit).toBe(toggle);
  expect(exit.getAttribute("aria-pressed")).toBe("true");
  expect(exit.parentElement).toBe(back.parentElement);
  fireEvent.click(exit);
  await screen.findByTestId("shared-document");
  // meiva:note
  // Narrow Inspector replaces the whole document section, so leaving it rebuilds
  // the reading area; the position comes back from the panel's own record.
  // meiva:link ui/web/src/docs/frontend-state/shared-context/shared-context.md
  expect(readingArea().scrollTop).toBe(180);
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
  const generation = 3;
  const node = "mini";
  const modified_at = "2026-12-13T08:00:00Z";
  const root = { kind: "workspace", path: "", agent_id: null } as const;
  const source = `host-doc:${agent}:${generation}:to-user`;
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
      conversation={{ agent, generation, workspace, readDocument, workspaceFile: active, workspaceTabs: tabs,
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
  renderPanel(<ApiProvider api={transport} frozenChat><Panel /></ApiProvider>);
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
  expect(screen.getByRole("button", { name: "a.md" })).toBeTruthy();
  expect(screen.getByRole("heading", { name: "Shared notes" })).toBeTruthy();
});

it.each([false, true])("renders CurrentInspector directly without shared-context toggle when workspace and readDocument are unavailable (mobile=%s)", (mobile) => {
  const agent = "0190a000-0000-7000-8000-000000000017";
  const generation = 0;
  renderPanel(
    <ApiProvider api={transport} frozenChat>
      <CurrentSharedContextPanel
        metadata={{ node: "mac-mini", harness: "claude_duet" }}
        conversation={{ agent, generation }}
        mobile={mobile}
        onClose={vi.fn()}
        inspecting={false}
        onDocument={vi.fn()}
        onInspect={vi.fn()}
      />
    </ApiProvider>,
  );

  expect(screen.getByTestId("shared-inspector")).toBeTruthy();
  expect(screen.getByText("Claude Duet")).toBeTruthy();
  expect(screen.getByText("mac-mini")).toBeTruthy();
  expect(screen.queryByTestId("open-inspector")).toBeNull();
  expect(screen.queryByRole("button", { name: /Inspector/i })).toBeNull();
  expect(screen.queryByTestId("path-bar")).toBeNull();
  expect(screen.queryByTestId("document-failure")).toBeNull();
  expect(screen.queryByText(/This file can't be shown here/i)).toBeNull();
  expect(transport.getWorkspaceFile).not.toHaveBeenCalled();
  expect(transport.getToUser).not.toHaveBeenCalled();
});
