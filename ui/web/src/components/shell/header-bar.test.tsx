// HeaderBar: label render + sidebar button (mobile) + Memory Graph / Fleet / Insights / Control navigation + children slot.

import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { BAR_DIVIDER_CLASS, BAR_HEIGHT_CLASS, ICON_SIZE_CLASS } from "@/lib/layout/layout";

import { HeaderBar } from "./header-bar";

afterEach(() => {
  cleanup();
});

describe("HeaderBar", () => {
  it("renders label text", () => {
    render(<HeaderBar label="Agent #5 · idle" onOpenSidebar={vi.fn()} />);
    expect(screen.getByText("Agent #5 · idle")).toBeTruthy();
  });

  it("click sidebar button → onOpenSidebar called", () => {
    const onOpen = vi.fn();
    render(<HeaderBar label="x" onOpenSidebar={onOpen} />);
    fireEvent.click(screen.getByRole("button", { name: "Open sidebar" }));
    expect(onOpen).toHaveBeenCalled();
  });

  it("floats above the timeline with a blurred translucent background", () => {
    // User ruling 2026-08-06: the header bar is a floating layer over the
    // full-bleed timeline surface (absolute + backdrop blur), not a sticky
    // row in the content column.
    const { container } = render(<HeaderBar label="x" onOpenSidebar={vi.fn()} />);
    const header = container.firstChild as HTMLElement;
    expect([...header.classList]).toContain("absolute");
    expect([...header.classList]).not.toContain("relative");
    expect(header.className).toContain("top-0");
    expect(header.className).toContain("z-20");
    expect(header.className).toContain("bg-background/80");
    expect(header.className).toContain("backdrop-blur-md");
  });

  it("puts the shared title height and inset divider on the outer header", () => {
    const { container } = render(<HeaderBar label="x" onOpenSidebar={vi.fn()} />);
    const header = container.querySelector("header")!;
    const inner = container.querySelector("header > div")!;

    expect(header.className).toContain(BAR_HEIGHT_CLASS);
    for (const dividerClass of BAR_DIVIDER_CLASS.split(" ")) {
      expect(header.className).toContain(dividerClass);
    }
    expect(header.className).not.toContain("border-b");
    expect(inner.className).not.toContain("border-b");
  });

  it("maxWidthCss centers the inner content with the timeline column", () => {
    const { container } = render(
      <HeaderBar label="x" onOpenSidebar={vi.fn()} maxWidthCss="768px" />,
    );
    const inner = container.querySelector("header > div");
    expect((inner as HTMLElement | null)?.style.maxWidth).toBe("768px");
    expect(inner?.className).toContain("mx-auto");
    // w-full: on narrow viewports (no maxWidthCss) the inner bar spans
    // the pane like every other bar instead of shrink-wrapping its
    // content (Task #881).
    expect(inner?.className).toContain("w-full");
  });

  it("children slot renders custom content on the right", () => {
    render(
      <HeaderBar label="x" onOpenSidebar={vi.fn()}>
        <span data-testid="header-extra">extra</span>
      </HeaderBar>,
    );
    expect(screen.getByTestId("header-extra")).toBeTruthy();
  });

  it("draws every bar glyph at the one shell icon size", () => {
    // meiva:note
    // User ruling 2026-10-29: the phone's menu glyph was a step larger than the
    // icon row it opens; the bar and the sidebar footer now share one size.
    // meiva:link ui/web/src/docs/frontend-components/home-shell-chrome/home-shell-chrome.md
    const { container } = render(
      <HeaderBar label="x" onOpenSidebar={vi.fn()} />,
    );
    const icons = container.querySelectorAll("svg");
    expect(icons.length).toBeGreaterThan(0);
    for (const icon of icons) expect(icon.getAttribute("class")).toContain(ICON_SIZE_CLASS);
  });

});

describe("native macOS title bar hooks", () => {
  const hostWindow = window as unknown as { __MEIVA_APP__?: { attachTitlebar?: (header: HTMLElement) => () => void } };

  afterEach(() => {
    delete hostWindow.__MEIVA_APP__;
  });

  it("attaches the header to the host title bar without a leading inset", () => {
    const detach = vi.fn();
    const attachTitlebar = vi.fn(() => detach);
    hostWindow.__MEIVA_APP__ = { attachTitlebar };

    const { container, unmount } = render(
      <HeaderBar label="Agent #1" onOpenSidebar={vi.fn()} />,
    );
    const header = container.querySelector("header")!;
    expect(attachTitlebar).toHaveBeenCalledWith(header);
    expect(header.hasAttribute("data-window-leading-header")).toBe(false);

    unmount();
    expect(detach).toHaveBeenCalledTimes(1);
  });

  it("renders external agent label without redundant external header badges or unread pill", () => {
    render(
      <HeaderBar
        label="Agent #9001 · Architect"
        onOpenSidebar={vi.fn()}
      />,
    );
    expect(screen.getByText("Agent #9001 · Architect")).toBeTruthy();
    expect(screen.queryByTestId("header-external-badge")).toBeNull();
    expect(screen.queryByTestId("header-external-host")).toBeNull();
    expect(screen.queryByTestId("header-external-status")).toBeNull();
    expect(screen.queryByTestId("header-unread-count")).toBeNull();
  });
});
