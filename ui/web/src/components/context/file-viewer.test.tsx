import { cleanup, fireEvent, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { renderWithBrowser } from "@/test-support/render";

import { BAR_HEIGHT_CLASS } from "@/lib/layout/layout";
import { ClosableFileTab, ContextTab, ContextTabs, PanelBarChrome } from "./panel-bar";

// meiva:note
// The panel as a file viewer: one bar of tabs and controls
// aligned with the conversation's header.
// meiva:link ui/web/src/docs/frontend-state/shared-context/shared-context.md
afterEach(cleanup);

function tabs(onSelect: (name: string) => void, onClose: (name: string) => void) {
  return (
    <ContextTabs>
      <ContextTab selected={false} onSelect={() => onSelect("shared")}>Shared context</ContextTab>
      <ClosableFileTab selected={false} name="main.py" path="/w/src/main.py" onSelect={() => onSelect("main.py")} onClose={() => onClose("main.py")} />
      <ClosableFileTab selected name="notes.md" path="/w/notes.md" onSelect={() => onSelect("notes.md")} onClose={() => onClose("notes.md")} />
    </ContextTabs>
  );
}

describe("panel bar", () => {
  it("shows the fixed tabs first, then each opened file without a type icon, and holds the panel's controls", () => {
    const events: string[] = [];
    renderWithBrowser(
      <PanelBarChrome mobile={false} inspecting={false} maximized={false}
        tabs={tabs((name) => events.push(`select:${name}`), (name) => events.push(`close:${name}`))}
        onMaximize={() => events.push("maximize")}
        onInspect={() => events.push("inspect")} onCollapse={() => events.push("collapse")} />,
    );
    const shown = screen.getAllByRole("tab");
    expect(shown.map((tab) => tab.textContent)).toEqual(["Shared context", "main.py", "notes.md"]);
    expect(shown[2].getAttribute("aria-selected")).toBe("true");
    expect(shown[2].querySelector("svg")).toBeNull();
    expect(screen.queryByRole("button", { name: "Home" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Refresh" })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Close notes.md" }));
    fireEvent.click(screen.getByRole("tab", { name: "Shared context" }));
    fireEvent.click(screen.getByRole("button", { name: "Fill the page" }));
    fireEvent.click(screen.getByTestId("open-inspector"));
    fireEvent.click(screen.getByTestId("context-panel-collapse"));
    expect(events).toEqual(["close:notes.md", "select:shared", "maximize", "inspect", "collapse"]);
  });

  it("keeps the full visible tab box interactive and keeps the horizontal scrollbar in the bottom gutter", () => {
    renderWithBrowser(
      <PanelBarChrome mobile={false} inspecting={false} maximized={false}
        tabs={tabs(vi.fn(), vi.fn())}
        onMaximize={vi.fn()}
        onInspect={vi.fn()} onCollapse={vi.fn()} />,
    );
    const bar = screen.getByTestId("panel-bar");
    expect(bar.classList).toContain(BAR_HEIGHT_CLASS);

    const sharedTab = screen.getByRole("tab", { name: "Shared context" });
    expect(sharedTab.classList).toContain("cursor-pointer");
    expect(sharedTab.classList).toContain("px-2");
    expect(sharedTab.classList).toContain("h-7");

    const fileTab = screen.getByRole("tab", { name: "main.py" });
    const fileTabWrapper = fileTab.parentElement!;
    expect(fileTab.classList).toContain("cursor-pointer");
    expect(fileTab.classList).toContain("h-full");
    expect(fileTab.classList).toContain("pl-2");
    expect(fileTab.classList).toContain("pr-1");
    expect(fileTabWrapper.classList).not.toContain("px-2");
    expect(fileTabWrapper.classList).not.toContain("pl-2");
    expect(fileTabWrapper.classList).not.toContain("gap-1");

    const tablist = screen.getByRole("tablist");
    expect(tablist.classList).toContain("py-1");
    const scrollbar = bar.querySelector('[data-slot="scroll-area-scrollbar"][data-orientation="horizontal"]');
    expect(scrollbar?.className).toContain("data-[orientation=horizontal]:h-1");
    expect(scrollbar?.className).toContain("data-[orientation=horizontal]:p-0");
    expect(scrollbar?.className).toContain("data-[orientation=horizontal]:border-t-0");
  });

  it("attaches the desktop panel bar to the native title bar, never the mobile one", () => {
    const hostWindow = window as unknown as { __MEIVA_APP__?: { attachTitlebar?: (header: HTMLElement) => () => void } };
    const detach = vi.fn();
    const attachTitlebar = vi.fn(() => detach);
    hostWindow.__MEIVA_APP__ = { attachTitlebar };
    const bar = (mobile: boolean) => (
      <PanelBarChrome mobile={mobile} inspecting={false} maximized={false} tabs={null} onMaximize={vi.fn()} onCollapse={vi.fn()} />
    );
    try {
      const { unmount } = renderWithBrowser(bar(false));
      const shown = screen.getByTestId("panel-bar");
      expect(attachTitlebar).toHaveBeenCalledWith(shown);
      expect(shown.hasAttribute("data-window-leading-header")).toBe(false);
      unmount();
      expect(detach).toHaveBeenCalledTimes(1);

      attachTitlebar.mockClear();
      renderWithBrowser(bar(true));
      expect(attachTitlebar).not.toHaveBeenCalled();
    } finally {
      delete hostWindow.__MEIVA_APP__;
    }
  });
});
