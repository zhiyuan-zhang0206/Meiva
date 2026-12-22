import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { renderWithBrowser } from "@/test-support/render";
import { resetTransport } from "@/lib/transport/tests/fake-api";
import { fakeBrowser } from "@/lib/browser/testing";
import { useStore } from "@/lib/state/store";
import { SettingsModal, SettingsModalHostView } from "./settings-modal";

function Schedules() { return <div>SCHEDULES_BODY</div>; }

function renderModal({
  open = true,
  onOpenChange = vi.fn(),
}: {
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
} = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return {
    onOpenChange,
    ...renderWithBrowser(
      <QueryClientProvider client={client}>
        <SettingsModal open={open} onOpenChange={onOpenChange} Schedules={Schedules} />
      </QueryClientProvider>,
      { browser: fakeBrowser({ href: window.location.href, idle: "immediate" }) },
    ),
  };
}

beforeEach(() => {
  resetTransport();
  useStore.setState({ settingsModalOpen: false });
});
afterEach(cleanup);

describe("SettingsModal", () => {
  it("renders nothing while closed (zero mounted panels or background polling)", () => {
    renderModal({ open: false });
    expect(screen.queryByTestId("settings-modal")).toBeNull();
    expect(screen.queryByText("SCHEDULES_BODY")).toBeNull();
  });

  it("opens on Schedules and hides the App section without an app bridge", async () => {
    renderModal();
    expect(screen.getByRole("dialog")).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Settings" })).toBeTruthy();
    expect(await screen.findByText("SCHEDULES_BODY")).toBeTruthy();

    const nav = screen.getByRole("navigation", { name: "Settings sections" });
    const buttons = within(nav).getAllByRole("button");
    expect(buttons.map((b) => b.textContent)).toEqual(["Schedules"]);
    expect(buttons[0]?.getAttribute("aria-current")).toBe("page");
  });

  it("closes via the header close button", () => {
    const { onOpenChange } = renderModal();
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });
});

describe("SettingsModalHostView shortcuts", () => {
  it("toggles open and closed on Cmd+, and Ctrl+,", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    renderWithBrowser(
      <QueryClientProvider client={client}>
        <SettingsModalHostView Schedules={Schedules} />
      </QueryClientProvider>,
      { browser: fakeBrowser({ href: "http://localhost/", idle: "immediate" }) },
    );

    expect(screen.queryByTestId("settings-modal")).toBeNull();
    fireEvent.keyDown(window, { key: ",", metaKey: true });
    expect(await screen.findByTestId("settings-modal")).toBeTruthy();

    fireEvent.keyDown(window, { key: ",", ctrlKey: true });
    expect(screen.queryByTestId("settings-modal")).toBeNull();
  });
});
