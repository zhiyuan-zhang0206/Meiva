import type { CSSProperties, ReactNode } from "react";
import { cleanup, screen } from "@testing-library/react";
import { renderWithBrowser } from "@/test-support/render";
import { afterEach, describe, expect, it } from "vitest";

// meiva:note
// The layout pieces this test hands the frame: plain elements that expose what the frame asked them
// for. The library measures a layout this document cannot
// produce, so the frame takes its pieces as a value — nothing replaces the package module.
const fakeParts = {
  PanelGroup: ({
    children,
    defaultLayout,
    orientation,
    className,
    style,
  }: {
    children: ReactNode;
    defaultLayout?: Record<string, number> | undefined;
    orientation: string;
    className?: string;
    style?: CSSProperties;
  }) => (
    <div
      data-testid="resizable-panel-group"
      data-slot="resizable-panel-group"
      data-orientation={orientation}
      data-default-layout={JSON.stringify(defaultLayout ?? null)}
      className={className}
      style={style}
    >
      {children}
    </div>
  ),
  Panel: ({
    children,
    defaultSize,
    id,
    maxSize,
    minSize,
  }: {
    children: ReactNode;
    defaultSize: string;
    id: string;
    maxSize?: string;
    minSize: string;
  }) => (
    <div
      data-slot="resizable-panel"
      data-panel-id={id}
      data-default-size={defaultSize}
      data-min-size={minSize}
      data-max-size={maxSize}
    >
      {children}
    </div>
  ),
  Handle: ({ className, style }: { className?: string; style?: CSSProperties }) => (
    <div data-slot="resizable-handle" className={className} style={style} />
  ),
} as unknown as LayoutParts;

import { HomeLayout, type LayoutParts } from "./home-layout";

afterEach(cleanup);

function panes() {
  return {
    parts: fakeParts,
    sidebar: <aside data-testid="agent-tree" />,
    main: <section data-testid="main-timeline" />,
    inspector: <aside data-testid="inspector-panel" />,
  };
}

function directPanels(group: HTMLElement): HTMLElement[] {
  return Array.from(group.children).filter(
    (child) => child.getAttribute("data-slot") === "resizable-panel",
  ) as HTMLElement[];
}

function directPanelDefaults(group: HTMLElement): number[] {
  return directPanels(group).map((panel) =>
    Number.parseFloat(panel.getAttribute("data-default-size") ?? ""),
  );
}

function directPanelIds(group: HTMLElement): (string | null)[] {
  return directPanels(group).map((panel) => panel.getAttribute("data-panel-id"));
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
    const groupBefore = screen.getAllByTestId("resizable-panel-group")[0];
    expect(directPanelIds(groupBefore)).toEqual(["panel-sidebar", "panel-main"]);

    rerender(
      <HomeLayout
        {...panes()}
        isNarrow={false}
        isLarge
        sidebarCollapsed
      />,
    );
    const groupCollapsed = screen.getAllByTestId("resizable-panel-group")[0];
    expect(groupCollapsed).toBe(groupBefore);
    expect(directPanelIds(groupCollapsed)).toEqual(["panel-main"]);
    expect(directPanelDefaults(groupCollapsed)).toEqual([100]);
    expect(screen.queryByTestId("agent-tree")).toBeNull();

    rerender(
      <HomeLayout
        {...panes()}
        isNarrow={false}
        isLarge
        sidebarCollapsed={false}
      />,
    );
    const groupAfter = screen.getAllByTestId("resizable-panel-group")[0];
    expect(groupAfter).toBe(groupBefore);
    expect(directPanelIds(groupAfter)).toEqual(["panel-sidebar", "panel-main"]);
    expect(screen.getByTestId("agent-tree")).toBeTruthy();
  });
});
