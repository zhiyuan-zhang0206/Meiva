// /control/schedules page tests — registered schedule inventory, hiding
// completed/cancelled rows, #ID & scope badges, NL draft (spawns writer +
// navigates), Switch enable/disable, Run now, managed vs custom delete guard,
// and expand detail (runs/logs without script preview).

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { fakeBrowser, type FakeBrowser } from "@/lib/browser/testing";
import type { ScheduleSummary, ScheduleView } from "@/lib/contracts/types";
import { useStore } from "@/lib/state/store";
import { WallClockProvider } from "@/lib/transport/transport-context";
import { resetTransport, transport } from "@/test-support/fake-api";
import { renderWithBrowser } from "@/test-support/render";

import { SchedulesPageView } from "./page";

beforeEach(() => {
  resetTransport();
});

const SCHEDULE: ScheduleSummary = {
  id: 12,
  name: "custom-nightly",
  description: "consolidate nightly",
  command: "python schedule.py",
  enabled: true,
  status: "scheduled",
  last_error: null,
  created_at: "2026-06-01T00:00:00Z",
  updated_at: "2026-06-29T09:00:00Z",
  machine: "gateway",
  owner_plugin: null,
  owner_agent_id: null,
  managed: false,
  placement_status: "ok",
  trigger_kind: "every",
  interval_seconds: 3600,
  run_at: null,
  cron_expr: null,
  timezone: "UTC",
  timeout_seconds: 600,
  on_owner_terminate: "keep",
  next_launch_at: "2026-06-29T10:00:00Z",
};

const FULL: ScheduleView = {
  ...SCHEDULE,
  script: "print('hi')",
};

const pushSpy = vi.fn();

afterEach(() => {
  cleanup();
});
beforeEach(() => {
  vi.restoreAllMocks();
  pushSpy.mockReset();
});

function makeQc() {
  return new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
}

function wrap(ui: React.ReactElement, browser?: FakeBrowser) {
  return renderWithBrowser(
    <WallClockProvider wallNow={() => Date.now()}>
      <QueryClientProvider client={makeQc()}>{ui}</QueryClientProvider>
    </WallClockProvider>,
    browser === undefined ? {} : { browser },
  );
}

describe("SchedulesPage", () => {
  it("ignores Enter while the draft is pending", async () => {
    transport.listSchedules.mockResolvedValue([]);
    const draft = transport.draftSchedule.mockReturnValue(new Promise(() => undefined));
    wrap(<SchedulesPageView navigate={pushSpy} />);
    const input = await screen.findByPlaceholderText(/Describe a scheduled task/);
    fireEvent.change(input, { target: { value: "run nightly" } });
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Create schedule" }).hasAttribute("disabled")).toBe(true),
    );
    fireEvent.keyDown(input, { key: "Enter" });
    expect(draft).toHaveBeenCalledOnce();
  });

  it("does not inherit automatic mutation retries", async () => {
    useStore.setState({ toast: null });
    transport.listSchedules.mockResolvedValue([]);
    const draft = transport.draftSchedule.mockRejectedValue(new Error("response lost"));
    const client = new QueryClient({ defaultOptions: { mutations: { retry: 3, retryDelay: 0 } } });
    renderWithBrowser(
      <WallClockProvider wallNow={() => Date.now()}>
        <QueryClientProvider client={client}>
          <SchedulesPageView navigate={pushSpy} />
        </QueryClientProvider>
      </WallClockProvider>,
    );
    const input = await screen.findByPlaceholderText(/Describe a scheduled task/);
    fireEvent.change(input, { target: { value: "run nightly" } });
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(useStore.getState().toast).toBe("Draft failed: response lost"));
    expect(draft).toHaveBeenCalledOnce();
    expect(pushSpy).not.toHaveBeenCalled();
  });

  it("shows loading spinner", () => {
    transport.listSchedules.mockReturnValue(new Promise<ScheduleSummary[]>(() => undefined));
    wrap(<SchedulesPageView navigate={pushSpy} />);
    expect(document.querySelector(".animate-spin")).toBeTruthy();
  });

  it("shows error state", async () => {
    transport.listSchedules.mockRejectedValue(new Error("fail"));
    wrap(<SchedulesPageView navigate={pushSpy} />);
    await waitFor(() => expect(screen.getByText(/Couldn't load schedules/)).toBeTruthy());
  });

  it("shows empty state", async () => {
    transport.listSchedules.mockResolvedValue([]);
    wrap(<SchedulesPageView navigate={pushSpy} />);
    await waitFor(() => expect(screen.getByText(/No schedules configured/)).toBeTruthy());
  });

  it("renders #ID, scope badge, status, trigger, and description without raw-create or edit controls", async () => {
    transport.listSchedules.mockResolvedValue([SCHEDULE]);
    wrap(<SchedulesPageView navigate={pushSpy} />);
    await waitFor(() => expect(screen.getByText("custom-nightly")).toBeTruthy());
    expect(screen.getByText("#12")).toBeTruthy();
    expect(screen.getByText("Cluster")).toBeTruthy();
    expect(screen.getByText("Enabled")).toBeTruthy();
    expect(screen.getByText("every")).toBeTruthy();
    const descCell = screen.getByText("consolidate nightly");
    expect(descCell.getAttribute("title")).toBe("consolidate nightly");

    expect(screen.queryByRole("button", { name: /Advanced script|New raw/i })).toBeNull();
    expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
  });

  it("hides completed and cancelled schedules, counts only registered rows, and omits Completed filter", async () => {
    const disabled: ScheduleSummary = {
      ...SCHEDULE,
      id: 2,
      name: "paused-job",
      enabled: false,
      status: "stopped",
    };
    const agentOwned: ScheduleSummary = {
      ...SCHEDULE,
      id: 3,
      name: "agent-job",
      owner_agent_id: 42,
    };
    const completed: ScheduleSummary = {
      ...SCHEDULE,
      id: 4,
      name: "finished-job",
      enabled: false,
      status: "completed",
    };
    const cancelled: ScheduleSummary = {
      ...SCHEDULE,
      id: 5,
      name: "cancelled-job",
      enabled: false,
      status: "cancelled",
    };
    transport.listSchedules.mockResolvedValue([SCHEDULE, disabled, agentOwned, completed, cancelled]);
    wrap(<SchedulesPageView navigate={pushSpy} />);

    await screen.findByText("agent-job");
    expect(screen.getByText("paused-job")).toBeTruthy();
    expect(screen.getByText("Agent #42")).toBeTruthy();
    expect(screen.queryByText("finished-job")).toBeNull();
    expect(screen.queryByText("cancelled-job")).toBeNull();
    expect(screen.getByText("(3/3)")).toBeTruthy();

    const scopeSelect = screen.getByLabelText<HTMLSelectElement>("Schedule scope");
    const optionValues = Array.from(scopeSelect.options).map((opt) => opt.value);
    expect(optionValues).toEqual(["all", "system", "agent"]);

    fireEvent.change(scopeSelect, { target: { value: "agent" } });
    expect(screen.getByText("(1/3)")).toBeTruthy();
    expect(screen.getByText("agent-job")).toBeTruthy();
    expect(screen.queryByText("custom-nightly")).toBeNull();

    fireEvent.change(scopeSelect, { target: { value: "system" } });
    expect(screen.getByText("(2/3)")).toBeTruthy();
    expect(screen.getByText("custom-nightly")).toBeTruthy();
    expect(screen.getByText("paused-job")).toBeTruthy();
    expect(screen.queryByText("agent-job")).toBeNull();
  });

  it("draft: spawns a writer and navigates to the conversation", async () => {
    transport.listSchedules.mockResolvedValue([]);
    const draft = transport.draftSchedule.mockResolvedValue({ agent_id: 42 });
    wrap(<SchedulesPageView navigate={pushSpy} />);
    await waitFor(() => expect(screen.getByText(/No schedules configured/)).toBeTruthy());

    const input = screen.getByPlaceholderText(/Describe a scheduled task/);
    fireEvent.change(input, { target: { value: "consolidate nightly" } });
    fireEvent.click(screen.getByRole("button", { name: "Create schedule" }));

    await waitFor(() => expect(draft).toHaveBeenCalledWith("consolidate nightly"));
    await waitFor(() => expect(pushSpy).toHaveBeenCalledWith("/"));
  });

  it("switch toggles an enabled schedule off and a stopped schedule on", async () => {
    const stopped: ScheduleSummary = {
      ...SCHEDULE,
      id: 2,
      name: "memory-arbiter",
      enabled: false,
      status: "stopped",
      managed: true,
    };
    transport.listSchedules.mockResolvedValue([SCHEDULE, stopped]);
    const stop = transport.stopSchedule.mockResolvedValue({ ...FULL, enabled: false });
    const start = transport.startSchedule.mockResolvedValue({ ...FULL, id: 2, enabled: true });
    wrap(<SchedulesPageView navigate={pushSpy} />);

    await screen.findByText("memory-arbiter");
    fireEvent.click(screen.getByRole("switch", { name: "Disable custom-nightly" }));
    await waitFor(() => expect(stop).toHaveBeenCalledWith(12));

    fireEvent.click(screen.getByRole("switch", { name: "Enable memory-arbiter" }));
    await waitFor(() => expect(start).toHaveBeenCalledWith(2));
  });

  it("run now: calls restartSchedule when enabled and is disabled when stopped", async () => {
    const stopped: ScheduleSummary = {
      ...SCHEDULE,
      id: 2,
      name: "stopped-job",
      enabled: false,
      status: "stopped",
    };
    transport.listSchedules.mockResolvedValue([SCHEDULE, stopped]);
    const restart = transport.restartSchedule.mockResolvedValue(FULL);
    wrap(<SchedulesPageView navigate={pushSpy} />);

    await screen.findByText("stopped-job");
    const enabledRow = screen.getByText("custom-nightly").closest("tr")!;
    const stoppedRow = screen.getByText("stopped-job").closest("tr")!;

    const enabledRunNow = within(enabledRow).getByRole<HTMLButtonElement>("button", { name: "Run now" });
    const stoppedRunNow = within(stoppedRow).getByRole<HTMLButtonElement>("button", { name: "Run now" });
    expect(enabledRunNow.disabled).toBe(false);
    expect(stoppedRunNow.disabled).toBe(true);

    fireEvent.click(enabledRunNow);
    await waitFor(() => expect(restart).toHaveBeenCalledWith(12));
  });

  it("hides Delete for managed (built-in and plugin) schedules and allows Delete for custom schedules", async () => {
    const builtin: ScheduleSummary = {
      ...SCHEDULE,
      id: 1,
      name: "memory-arbiter",
      managed: true,
    };
    const plugin: ScheduleSummary = {
      ...SCHEDULE,
      id: 2,
      name: "ops:sync",
      owner_plugin: "ops",
      managed: true,
    };
    transport.listSchedules.mockResolvedValue([builtin, plugin, SCHEDULE]);
    const del = transport.deleteSchedule.mockResolvedValue({ status: "deleted" });
    window.confirm = vi.fn(() => true);
    wrap(<SchedulesPageView navigate={pushSpy} />);

    await screen.findByText("ops:sync");
    const builtinRow = screen.getByText("memory-arbiter").closest("tr")!;
    const pluginRow = screen.getByText("ops:sync").closest("tr")!;
    const customRow = screen.getByText("custom-nightly").closest("tr")!;

    expect(within(builtinRow).getByText("Built-in")).toBeTruthy();
    expect(within(pluginRow).getByText("Plugin · ops")).toBeTruthy();
    expect(within(builtinRow).queryByRole("button", { name: "Delete" })).toBeNull();
    expect(within(pluginRow).queryByRole("button", { name: "Delete" })).toBeNull();

    fireEvent.click(within(customRow).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(del).toHaveBeenCalledWith(12));
  });

  it("expand: shows last_error, logs, and run history without fetching or rendering script", async () => {
    const errored: ScheduleSummary = { ...SCHEDULE, last_error: "boom traceback" };
    transport.listSchedules.mockResolvedValue([errored]);
    transport.scheduleLogs.mockResolvedValue({ source: "latest", lines: ["log-line-1"] });
    transport.scheduleRuns.mockResolvedValue([
      { id: 7, ran_at: "2026-06-29T09:00:00Z", ok: true, agent_id: 5, note: "did the thing" },
    ]);
    wrap(<SchedulesPageView navigate={pushSpy} />);
    await screen.findByText("custom-nightly");

    fireEvent.click(screen.getByRole("button", { name: "Expand" }));
    await waitFor(() => expect(screen.getByText("log-line-1")).toBeTruthy());
    expect(screen.getByText(/boom traceback/)).toBeTruthy();
    expect(screen.getByText(/did the thing/)).toBeTruthy();
    expect(screen.queryByText("Script")).toBeNull();
    expect(transport.getSchedule).not.toHaveBeenCalled();
  });

  it("expand: an in-progress run renders as … (ok=null), an interrupted one as ✗", async () => {
    transport.listSchedules.mockResolvedValue([SCHEDULE]);
    transport.scheduleLogs.mockResolvedValue({ source: "none", lines: [] });
    transport.scheduleRuns.mockResolvedValue([
      { id: 9, ran_at: "2026-06-30T09:00:00Z", ok: null, agent_id: null, note: null },
      { id: 8, ran_at: "2026-06-29T09:00:00Z", ok: false, agent_id: null, note: "interrupted" },
      { id: 7, ran_at: "2026-06-29T08:00:00Z", ok: true, agent_id: null, note: null },
    ]);
    wrap(<SchedulesPageView navigate={pushSpy} />);
    await screen.findByText("custom-nightly");
    fireEvent.click(screen.getByRole("button", { name: "Expand" }));
    await waitFor(() => expect(screen.getByText(/…/)).toBeTruthy());
    expect(screen.getByText(/interrupted/)).toBeTruthy();
  });

  it("does not refetch expanded schedule logs before 15 seconds", async () => {
    transport.listSchedules.mockResolvedValue([SCHEDULE]);
    const logs = transport.scheduleLogs.mockResolvedValue({ source: "none", lines: [] });
    transport.scheduleRuns.mockResolvedValue([]);
    const view = wrap(<SchedulesPageView navigate={pushSpy} />);
    await screen.findByText("custom-nightly");

    vi.useFakeTimers();
    try {
      fireEvent.click(screen.getByRole("button", { name: "Expand" }));
      await act(async () => {
        await Promise.resolve();
      });
      expect(logs).toHaveBeenCalledTimes(1);

      await act(async () => {
        await vi.advanceTimersByTimeAsync(14_999);
      });
      expect(logs).toHaveBeenCalledTimes(1);

      await act(async () => {
        await vi.advanceTimersByTimeAsync(1);
      });
      expect(logs).toHaveBeenCalledTimes(2);
    } finally {
      view.unmount();
      vi.useRealTimers();
    }
  });

  it("deep-links to ?schedule=<id> by expanding, highlighting, and scrolling that row into view", async () => {
    const second: ScheduleSummary = { ...SCHEDULE, id: 2, name: "linked-schedule" };
    transport.listSchedules.mockResolvedValue([SCHEDULE, second]);
    transport.scheduleLogs.mockResolvedValue({ source: "latest", lines: ["linked-log"] });
    transport.scheduleRuns.mockResolvedValue([]);

    const browser = fakeBrowser({ href: "/control/schedules?schedule=2" });
    wrap(<SchedulesPageView navigate={pushSpy} />, browser);

    const linkedCell = await screen.findByText("linked-schedule");
    const row = linkedCell.closest("tr");
    expect(row?.getAttribute("data-highlighted")).toBe("true");
    expect(screen.getByLabelText<HTMLSelectElement>("Schedule scope").value).toBe("all");
    await waitFor(() => expect(screen.getByText("linked-log")).toBeTruthy());
    expect(browser.actions.scrolled.some((entry) => entry.target === row)).toBe(true);
  });

  it("ignores invalid ?schedule query parameters", async () => {
    transport.listSchedules.mockResolvedValue([SCHEDULE]);
    const browser = fakeBrowser({ href: "/control/schedules?schedule=not-a-number" });
    wrap(<SchedulesPageView navigate={pushSpy} />, browser);

    const cell = await screen.findByText("custom-nightly");
    expect(cell.closest("tr")?.getAttribute("data-highlighted")).toBeNull();
    expect(transport.scheduleLogs).not.toHaveBeenCalled();
  });

  it("expands and highlights the focusedScheduleId passed from the Settings modal", async () => {
    const second: ScheduleSummary = { ...SCHEDULE, id: 2, name: "modal-linked-schedule" };
    transport.listSchedules.mockResolvedValue([SCHEDULE, second]);
    transport.scheduleLogs.mockResolvedValue({ source: "latest", lines: ["modal-log"] });
    transport.scheduleRuns.mockResolvedValue([]);

    wrap(<SchedulesPageView navigate={pushSpy} focusedScheduleId={2} />);

    const linkedCell = await screen.findByText("modal-linked-schedule");
    const row = linkedCell.closest("tr");
    expect(row?.getAttribute("data-highlighted")).toBe("true");
    await waitFor(() => expect(screen.getByText("modal-log")).toBeTruthy());
  });
});

describe("Schedule status meaning", () => {
  it("keeps an unconfirmed stop visible without a green running indicator", async () => {
    transport.listSchedules.mockResolvedValue([{ ...SCHEDULE, enabled: false, status: "running" }]);
    wrap(<SchedulesPageView navigate={pushSpy} />);
    const status = await screen.findByText("Stop unconfirmed");
    expect(status.className).not.toContain("green");
    expect(screen.getByRole<HTMLButtonElement>("button", { name: "Run now" }).disabled).toBe(true);
  });

  it("reports a failed disabled schedule as requiring attention", async () => {
    transport.listSchedules.mockResolvedValue([{ ...SCHEDULE, enabled: false, status: "error" }]);
    wrap(<SchedulesPageView navigate={pushSpy} />);
    expect(await screen.findByText("Needs attention")).toBeTruthy();
    expect(screen.queryByText("Stopped")).toBeNull();
  });
});

describe("IME confirmation", () => {
  it.each([{ isComposing: true }, { isComposing: false, keyCode: 229 }])(
    "keeps the draft during composition %j and accepts a subsequent Shift+Enter",
    async (ime) => {
      transport.listSchedules.mockResolvedValue([]);
      const draft = transport.draftSchedule.mockReturnValue(new Promise(() => undefined));
      wrap(<SchedulesPageView navigate={pushSpy} />);
      const input = await screen.findByPlaceholderText(/Describe a scheduled task/);
      fireEvent.change(input, { target: { value: "draft request" } });
      expect(fireEvent.keyDown(input, { key: "Enter", ...ime })).toBe(true);
      expect(draft).not.toHaveBeenCalled();
      expect((input as HTMLInputElement).value).toBe("draft request");
      fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
      await waitFor(() => expect(draft).toHaveBeenCalledOnce());
    },
  );
});
