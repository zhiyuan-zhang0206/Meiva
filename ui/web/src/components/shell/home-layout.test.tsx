import { cleanup, screen } from "@testing-library/react";
import { renderWithBrowser } from "@/test-support/render";
import { afterEach, describe, expect, it } from "vitest";

import { HomeLayout } from "./home-layout";

afterEach(cleanup);

function panes() {
  return {
    sidebar: <aside data-testid="agent-tree" />,
    main: <section data-testid="main-timeline" />,
    inspector: <aside data-testid="inspector-panel" />,
  };
}

function outerGroup(): HTMLElement {
  return document.querySelector<HTMLElement>('[data-slot="resizable-panel-group"]')!;
}

function directPanelIds(group: HTMLElement): (string | null)[] {
  return Array.from(group.children)
    .filter((child) => child.getAttribute("data-slot") === "resizable-panel")
    .map((panel) => panel.getAttribute("data-testid"));
}

describe("HomeLayout frame contract", () => {

  it("keeps the PanelGroup mounted while collapsing and expanding the left sidebar", () => {
    const { rerender } = renderWithBrowser(
      <HomeLayout
        {...panes()}
        isNarrow={false}
        isLarge
        sidebarCollapsed={false}
      />,
    );
    const groupBefore = outerGroup();
    const mainBefore = screen.getByTestId("main-timeline");
    expect(directPanelIds(groupBefore)).toEqual(["panel-sidebar", "panel-main"]);

    rerender(
      <HomeLayout
        {...panes()}
        isNarrow={false}
        isLarge
        sidebarCollapsed
      />,
    );
    const groupCollapsed = outerGroup();
    expect(groupCollapsed).toBe(groupBefore);
    expect(directPanelIds(groupCollapsed)).toEqual(["panel-main"]);
    expect(screen.getByTestId("main-timeline")).toBe(mainBefore);
    expect(screen.queryByTestId("agent-tree")).toBeNull();

    rerender(
      <HomeLayout
        {...panes()}
        isNarrow={false}
        isLarge
        sidebarCollapsed={false}
      />,
    );
    const groupAfter = outerGroup();
    expect(groupAfter).toBe(groupBefore);
    expect(directPanelIds(groupAfter)).toEqual(["panel-sidebar", "panel-main"]);
    expect(screen.getByTestId("agent-tree")).toBeTruthy();
    expect(screen.getByTestId("main-timeline")).toBe(mainBefore);
  });
});
