import { cleanup, fireEvent, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { renderWithBrowser } from "@/test-support/render";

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
  it("selects, closes and drives the panel controls from one bar", () => {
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
    expect(screen.getByRole("tablist", { name: "Workbench tabs" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Hide workbench" })).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Close notes.md" }));
    fireEvent.click(screen.getByRole("tab", { name: "Shared context" }));
    fireEvent.click(screen.getByRole("button", { name: "Fill the page" }));
    fireEvent.click(screen.getByTestId("open-inspector"));
    fireEvent.click(screen.getByTestId("context-panel-collapse"));
    expect(events).toEqual(["close:notes.md", "select:shared", "maximize", "inspect", "collapse"]);
  });
});
