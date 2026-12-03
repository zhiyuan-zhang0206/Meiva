import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { renderWithBrowser } from "@/test-support/render";
import { resetTransport } from "@/test-support/fake-api";
import { fakeBrowser } from "@/lib/browser/testing";
import { useStore } from "@/lib/state/store";
import { ControlRedirectView } from "./page";
import { SettingsModal, SettingsModalHostView, panelFor } from "./settings-modal";

function Config() { return <div>GENERAL_CONFIG</div>; }
function Display() { return <div>GENERAL_DISPLAY</div>; }
function Plugins() { return <div>PLUGINS_BODY</div>; }
function Mcp() { return <div>MCP_BODY</div>; }
function Skills() { return <div>SKILLS_BODY</div>; }
function Schedules({ focusedScheduleId }: { focusedScheduleId?: number | null }) {
  return <div>SCHEDULES_BODY:{focusedScheduleId ?? "none"}</div>;
}
function Status() { return <div>STATUS_BODY</div>; }

function renderModal({
  open = true,
  initialAnchor = "config",
  scheduleId = null,
  onOpenChange = vi.fn(),
}: {
  open?: boolean;
  initialAnchor?: string;
  scheduleId?: number | null;
  onOpenChange?: (open: boolean) => void;
} = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return {
    onOpenChange,
    ...renderWithBrowser(
      <QueryClientProvider client={client}>
        <SettingsModal
          open={open}
          initialAnchor={initialAnchor}
          scheduleId={scheduleId}
          onOpenChange={onOpenChange}
          Config={Config}
          Display={Display}
          Plugins={Plugins}
          Mcp={Mcp}
          Skills={Skills}
          Schedules={Schedules}
          Status={Status}
        />
      </QueryClientProvider>,
      { browser: fakeBrowser({ href: window.location.href, idle: "immediate" }) },
    ),
  };
}

beforeEach(() => {
  resetTransport();
  useStore.setState({
    settingsModal: { open: false, anchor: "config", scheduleId: null },
  });
});
afterEach(cleanup);

describe("SettingsModal", () => {
  it("renders nothing while closed (zero mounted panels or background polling)", () => {
    renderModal({ open: false });
    expect(screen.queryByTestId("settings-modal")).toBeNull();
    expect(screen.queryByText("GENERAL_CONFIG")).toBeNull();
    expect(screen.queryByText("STATUS_BODY")).toBeNull();
  });

  it("organizes left navigation into Preferences, Manage, and System with exact item order", async () => {
    renderModal();
    expect(screen.getByRole("dialog")).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Settings" })).toBeTruthy();
    expect(await screen.findByText("GENERAL_CONFIG")).toBeTruthy();
    expect(screen.getByText("GENERAL_DISPLAY")).toBeTruthy();
    expect(screen.queryByText("SCHEDULES_BODY:none")).toBeNull();
    expect(screen.queryByText("STATUS_BODY")).toBeNull();
    expect(screen.queryByText(/Open advanced settings/)).toBeNull();

    const nav = screen.getByRole("navigation", { name: "Settings sections" });
    const labels = within(nav).getAllByRole("button").map((b) => b.textContent);
    expect(labels).toEqual([
      "General",
      "Schedules",
      "Skills",
      "Plugins",
      "MCP",
      "Status",
    ]);
  });

  it("switches to Status and Schedules cleanly", async () => {
    renderModal();
    const nav = screen.getByRole("navigation", { name: "Settings sections" });

    fireEvent.click(within(nav).getByRole("button", { name: "Status" }));
    expect(await screen.findByText("STATUS_BODY")).toBeTruthy();
    expect(screen.queryByText("GENERAL_CONFIG")).toBeNull();

    fireEvent.click(within(nav).getByRole("button", { name: "Schedules" }));
    expect(await screen.findByText("SCHEDULES_BODY:none")).toBeTruthy();
    expect(within(nav).getByRole("button", { name: "Schedules" }).getAttribute("aria-current")).toBe("page");
  });

  it("forwards focusedScheduleId to Schedules", async () => {
    renderModal({ initialAnchor: "schedules", scheduleId: 17 });
    expect(await screen.findByText("SCHEDULES_BODY:17")).toBeTruthy();
  });

  it("maps legacy control and insights anchors to the right Settings panels", () => {
    expect(panelFor("config-communication")).toBe("config");
    expect(panelFor("display-timeline")).toBe("config");
    expect(panelFor("display-sidebar")).toBe("config");
    expect(panelFor("status")).toBe("status");
    expect(panelFor("ops")).toBe("status");
    expect(panelFor("ops-alerts")).toBe("status");
    expect(panelFor("schedules")).toBe("schedules");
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
        <SettingsModalHostView
          Config={Config}
          Display={Display}
          Plugins={Plugins}
          Mcp={Mcp}
          Skills={Skills}
          Schedules={Schedules}
          Status={Status}
        />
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

describe("/control compatibility redirect", () => {
  it("opens Settings modal to the URL hash and schedule query param and replaces to /", async () => {
    const replace = vi.fn();
    renderWithBrowser(<ControlRedirectView replace={replace} />, {
      browser: fakeBrowser({ href: "http://localhost/control?schedule=9#schedules" }),
    });
    await waitFor(() => expect(replace).toHaveBeenCalledWith("/"));
    expect(useStore.getState().settingsModal).toEqual({
      open: true,
      anchor: "schedules",
      scheduleId: 9,
    });
  });
});
