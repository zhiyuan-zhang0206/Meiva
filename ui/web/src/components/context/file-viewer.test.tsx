import { cleanup, fireEvent, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";

import { useWorkspaceFileStore } from "@/lib/context/workspace-file-store";
import { WallClockProvider } from "@/lib/transport/transport-context";
import { resetTransport } from "@/test-support/fake-api";
import { TestStreamProvider } from "@/test-support/fake-stream";
import { renderWithBrowser } from "@/test-support/render";

import { PanelBar } from "./panel-bar";

// meiva:note
// The panel as a file viewer (user rulings 2026-11-20 / 2026-11-21): one bar of tabs and controls,
// a path bar whose folders drop down like a file manager's, and a tree for the full-page viewer that
// can browse another agent's workspace.
// meiva:link ui/web/src/docs/frontend-state/shared-context/shared-context.md
let qc: QueryClient;
function Wrapper({ children }: { children: ReactNode }) {
  return (
    <WallClockProvider wallNow={() => Date.now()}>
      <QueryClientProvider client={qc}>
        <TestStreamProvider>{children}</TestStreamProvider>
      </QueryClientProvider>
    </WallClockProvider>
  );
}
const store = () => useWorkspaceFileStore.getState();

beforeEach(() => {
  qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  resetTransport();
  useWorkspaceFileStore.setState({ activeFile: null, tabs: {}, recent: [], maximized: false, navigator: null });
});
afterEach(cleanup);

describe("panel bar", () => {
  it("shows the fixed tabs first, then each opened file without a type icon, and holds the panel's controls", () => {
    store().openFile({ agentId: 7, path: "/w/src/main.py" });
    store().openFile({ agentId: 7, path: "/w/notes.md" });
    const inspected: string[] = [];
    renderWithBrowser(<PanelBar agentId={7} mobile={false} inspecting={false} onInspect={() => inspected.push("inspect")} onCollapse={() => inspected.push("collapse")} />, { wrapper: Wrapper });
    const tabs = screen.getAllByRole("tab");
    expect(tabs.map((tab) => tab.textContent)).toEqual(["Shared context", "main.py", "notes.md"]);
    expect(tabs[2].getAttribute("aria-selected")).toBe("true");
    expect(tabs[2].querySelector("svg")).toBeNull();
    expect(screen.queryByRole("button", { name: "Home" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Refresh" })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Close notes.md" }));
    expect(store().activeFile?.path).toBe("/w/src/main.py");
    fireEvent.click(screen.getByRole("tab", { name: "Shared context" }));
    expect(store().activeFile).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Fill the page" }));
    expect(store().maximized).toBe(true);
    fireEvent.click(screen.getByTestId("open-inspector"));
    fireEvent.click(screen.getByTestId("context-panel-collapse"));
    expect(inspected).toEqual(["inspect", "collapse"]);
  });

  it("attaches desktop panel bar to the native title bar and reserves leading space only when maximized without sidebar", () => {
    const hostWindow = window as unknown as { __MEIVA_APP__?: { attachTitlebar?: (header: HTMLElement) => () => void } };
    const detach = vi.fn();
    const attachTitlebar = vi.fn(() => detach);
    hostWindow.__MEIVA_APP__ = { attachTitlebar };
    try {
      const { rerender, unmount } = renderWithBrowser(
        <PanelBar agentId={7} mobile={false} inspecting={false} />,
        { wrapper: Wrapper },
      );
      const bar = screen.getByTestId("panel-bar");
      expect(attachTitlebar).toHaveBeenCalledWith(bar);
      expect(bar.hasAttribute("data-window-leading-header")).toBe(false);

      rerender(<PanelBar agentId={7} mobile={false} inspecting={false} onOpenSidebar={vi.fn()} />);
      expect(bar.hasAttribute("data-window-leading-header")).toBe(true);
      unmount();
      expect(detach).toHaveBeenCalledTimes(1);

      attachTitlebar.mockClear();
      renderWithBrowser(<PanelBar agentId={7} mobile inspecting={false} />, { wrapper: Wrapper });
      expect(attachTitlebar).not.toHaveBeenCalled();
    } finally {
      delete hostWindow.__MEIVA_APP__;
    }
  });
});
