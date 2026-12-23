"use client";

import { cleanup, fireEvent, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, beforeEach } from "vitest";

import { ICON_SIZE_CLASS } from "@/lib/layout/layout";
import { useStore } from "@/lib/state/store";

import { SidebarFooter } from "./footer";
import { renderWithProviders } from "@/test-support/render";
import { resetTransport } from "@/lib/transport/tests/fake-api";

beforeEach(() => {
  resetTransport();
  useStore.setState({ settingsModalOpen: false });
  window.localStorage.clear();
});

// meiva:note
// The footer's status cards age on the page's clock; the real one keeps this file's strings as they
// were, since no case asserts a particular age.
function renderFooter(ui: React.ReactElement) {
  return renderWithProviders(ui, { wallNow: () => Date.now() });
}

afterEach(cleanup);

describe("SidebarFooter icon row", () => {
  // meiva:note
  // The footer's rule is its own and never aligned with the composer's: it neither tracks the
  // composer's measured height (a divider that followed the composer's line read as its own
  // apparatus) nor borrows the composer's band (its `pt-3 pb-6` padding and `min-h-9` control row),
  // which would make the footer's rule derive from the composer's.
  // meiva:link ui/web/src/docs/frontend-components/home-shell-chrome/bottom-rules.md
  it("keeps its own band height instead of tracking the composer", () => {
    renderFooter(<SidebarFooter />);
    const footer = screen.getByTestId("sidebar-footer");
    expect(footer.style.minHeight).toBe("");
    expect(footer.style.getPropertyValue("--composer-band-height")).toBe("");
  });

  it("draws the sidebar's own compact band, not the composer's", () => {
    renderFooter(<SidebarFooter />);
    const footer = screen.getByTestId("sidebar-footer");
    const classes = footer.className.split(" ");
    for (const cls of ["border-t", "py-1"]) expect(classes).toContain(cls);
    for (const cls of ["pt-2", "pb-3", "pt-3", "pb-6"]) expect(classes).not.toContain(cls);
    const row = footer.firstElementChild!;
    expect(row.className.split(" ")).not.toContain("min-h-9");
  });

  it("puts every row glyph on the one shell icon size", () => {
    // meiva:note
    // The composer's upload glyph (16px) is the
    // reference for the shell's icon buttons.
    // meiva:link ui/web/src/docs/frontend-components/home-shell-chrome/home-shell-chrome.md
    renderFooter(<SidebarFooter />);
    const icons = screen.getByTestId("sidebar-footer").querySelectorAll("svg");
    expect(icons.length).toBeGreaterThan(0);
    for (const icon of icons) expect(icon.getAttribute("class")).toContain(ICON_SIZE_CLASS);
  });

  it("puts only the hidden-agents toggle and Settings on the right", () => {
    renderFooter(<SidebarFooter />);
    const row = screen.getByTestId("sidebar-settings").parentElement!;
    const labels = [...row.querySelectorAll("[aria-label]")].map((node) => node.getAttribute("aria-label"));
    expect(labels).toEqual(["Show hidden agents", "Settings"]);
    expect(screen.queryByRole("button", { name: "Fleet" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Insights" })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Settings" }));
    expect(useStore.getState().settingsModalOpen).toBe(true);
  });

  it("remembers the hidden-agents choice on this device", () => {
    renderFooter(<SidebarFooter />);
    const toggle = screen.getByRole("button", { name: "Show hidden agents" });
    expect(toggle.getAttribute("aria-pressed")).toBe("false");
    fireEvent.click(toggle);
    expect(toggle.getAttribute("aria-pressed")).toBe("true");
    cleanup();
    renderFooter(<SidebarFooter />);
    expect(screen.getByRole("button", { name: "Show hidden agents" }).getAttribute("aria-pressed")).toBe("true");
  });
});
