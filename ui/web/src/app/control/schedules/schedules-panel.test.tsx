import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { fakeBrowser, type FakeBrowser } from "@/lib/browser/testing";
import type { NodeSchedulesSnapshot, NodeScheduleTarget, ScheduleSummary, ScheduleView } from "@/lib/contracts/types";
import type { NodeSchedulesClient } from "@/lib/transport/api";
import { ApiProvider, WallClockProvider } from "@/lib/transport/transport-context";
import { resetTransport, transport } from "@/lib/transport/tests/fake-api";
import { renderWithBrowser } from "@/test-support/render";

import { SchedulesPanel } from "./schedules-panel";

const SCHEDULE: ScheduleSummary = {
  id: 12,
  schedule_key: "gateway:machine::12",
  host: "gateway",
  scope: "machine",
  scope_agent: null,
  name: "custom-nightly",
  description: "consolidate nightly",
  command: "python schedule.py",
  enabled: true,
  status: "scheduled",
  last_error: null,
  created_at: "2026-06-01T00:00:00Z",
  updated_at: "2026-06-29T09:00:00Z",
  machine: "gateway",
  host_plugin: null,
  host_agent_id: null,
  managed: false,
  placement_status: "ok",
  placement_reason: null,
  trigger_kind: "every",
  interval_seconds: 3600,
  run_at: null,
  cron_expr: null,
  timezone: "UTC",
  timeout_seconds: 600,
  next_launch_at: "2026-06-29T10:00:00Z",
};

// A schedule on the default host and scope; its key follows its id unless the override names one.
function scheduleRow(over: Partial<ScheduleSummary>): ScheduleSummary {
  const id = over.id ?? SCHEDULE.id;
  return { ...SCHEDULE, schedule_key: `gateway:machine::${id}`, ...over };
}

function target(id: number): NodeScheduleTarget {
  return { host: "gateway", scope: "machine", id, scope_agent: null };
}

function snapshot(schedules: ScheduleSummary[]): NodeSchedulesSnapshot {
  return { observed_at: "2026-06-29T09:00:00Z", schedules, unavailable_nodes: [], unavailable_scopes: [] };
}

const FULL: ScheduleView = {
  ...SCHEDULE,
  script: "print('hi')",
};

afterEach(() => {
  cleanup();
});
beforeEach(() => {
  resetTransport();
  vi.restoreAllMocks();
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

describe("SchedulesPanel", () => {
  it("shows loading spinner", () => {
    transport.nodeSchedules.list.mockReturnValue(new Promise<NodeSchedulesSnapshot>(() => undefined));
    wrap(<SchedulesPanel />);
    expect(document.querySelector(".animate-spin")).toBeTruthy();
  });

  it("shows error state", async () => {
    transport.nodeSchedules.list.mockRejectedValue(new Error("fail"));
    wrap(<SchedulesPanel />);
    await waitFor(() => expect(screen.getByText(/Couldn't load schedules/)).toBeTruthy());
  });

  it("shows empty state without natural-language create input", async () => {
    transport.nodeSchedules.list.mockResolvedValue(snapshot([]));
    wrap(<SchedulesPanel />);
    await waitFor(() => expect(screen.getByText(/No schedules configured/)).toBeTruthy());
    expect(screen.queryByRole("button", { name: "Create schedule" })).toBeNull();
    expect(screen.queryByPlaceholderText(/Describe a scheduled task/)).toBeNull();
  });

  it("renders #ID, scope badge, status, trigger, and description without raw-create or edit controls", async () => {
    transport.nodeSchedules.list.mockResolvedValue(snapshot([SCHEDULE]));
    wrap(<SchedulesPanel />);
    await waitFor(() => expect(screen.getByText("custom-nightly")).toBeTruthy());
    expect(screen.getByText("#12")).toBeTruthy();
    expect(screen.getByText("Cluster")).toBeTruthy();
    expect(screen.getByText("Enabled")).toBeTruthy();
    expect(screen.getByText("every")).toBeTruthy();
    const descCell = screen.getByText("consolidate nightly");
    expect(descCell.getAttribute("title")).toBe("consolidate nightly");

    expect(screen.queryByRole("button", { name: /Advanced script|New raw|Create schedule/i })).toBeNull();
    expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
  });

  it("hides completed and cancelled schedules, counts only registered rows, and omits Completed filter", async () => {
    const disabled = scheduleRow({
      id: 2,
      name: "paused-job",
      enabled: false,
      status: "stopped",
    });
    const agentOwned = scheduleRow({
      id: 3,
      name: "agent-job",
      host_agent_id: 42,
    });
    const completed = scheduleRow({
      id: 4,
      name: "finished-job",
      enabled: false,
      status: "completed",
    });
    const cancelled = scheduleRow({
      id: 5,
      name: "cancelled-job",
      enabled: false,
      status: "cancelled",
    });
    transport.nodeSchedules.list.mockResolvedValue(snapshot([SCHEDULE, disabled, agentOwned, completed, cancelled]));
    wrap(<SchedulesPanel />);

    await screen.findByText("agent-job");
    expect(screen.getByText("paused-job")).toBeTruthy();
    expect(screen.getByText("an agent")).toBeTruthy();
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

  it("switch toggles an enabled schedule off and a paused schedule on", async () => {
    const paused = scheduleRow({
      id: 2,
      name: "memory-arbiter",
      enabled: false,
      status: "stopped",
      managed: true,
    });
    transport.nodeSchedules.list.mockResolvedValue(snapshot([SCHEDULE, paused]));
    const stop = transport.nodeSchedules.stop.mockResolvedValue({ ...FULL, enabled: false });
    const start = transport.nodeSchedules.start.mockResolvedValue({ ...FULL, id: 2, enabled: true });
    wrap(<SchedulesPanel />);

    await screen.findByText("memory-arbiter");
    fireEvent.click(screen.getByRole("switch", { name: "Disable custom-nightly" }));
    await waitFor(() => expect(stop).toHaveBeenCalledWith(target(12)));

    fireEvent.click(screen.getByRole("switch", { name: "Enable memory-arbiter" }));
    await waitFor(() => expect(start).toHaveBeenCalledWith(target(2)));
  });

  it("run now: calls runNow when enabled and is disabled when paused", async () => {
    const paused = scheduleRow({
      id: 2,
      name: "paused-job",
      enabled: false,
      status: "stopped",
    });
    transport.nodeSchedules.list.mockResolvedValue(snapshot([SCHEDULE, paused]));
    const restart = transport.nodeSchedules.runNow.mockResolvedValue(FULL);
    wrap(<SchedulesPanel />);

    await screen.findByText("paused-job");
    const enabledRow = screen.getByText("custom-nightly").closest("tr")!;
    const pausedRow = screen.getByText("paused-job").closest("tr")!;

    const enabledRunNow = within(enabledRow).getByRole<HTMLButtonElement>("button", { name: "Run now" });
    const pausedRunNow = within(pausedRow).getByRole<HTMLButtonElement>("button", { name: "Run now" });
    expect(enabledRunNow.disabled).toBe(false);
    expect(pausedRunNow.disabled).toBe(true);

    fireEvent.click(enabledRunNow);
    await waitFor(() => expect(restart).toHaveBeenCalledWith(target(12)));
  });

  it("hides Delete for managed (built-in and plugin) schedules and allows Delete for custom schedules", async () => {
    const builtin = scheduleRow({
      id: 1,
      name: "memory-arbiter",
      managed: true,
    });
    const plugin = scheduleRow({
      id: 2,
      name: "ops:sync",
      host_plugin: "ops",
      managed: true,
    });
    transport.nodeSchedules.list.mockResolvedValue(snapshot([builtin, plugin, SCHEDULE]));
    const del = transport.nodeSchedules.delete.mockResolvedValue({ status: "deleted" });
    window.confirm = vi.fn(() => true);
    wrap(<SchedulesPanel />);

    await screen.findByText("ops:sync");
    const builtinRow = screen.getByText("memory-arbiter").closest("tr")!;
    const pluginRow = screen.getByText("ops:sync").closest("tr")!;
    const customRow = screen.getByText("custom-nightly").closest("tr")!;

    expect(within(builtinRow).getByText("Built-in")).toBeTruthy();
    expect(within(pluginRow).getByText("Plugin · ops")).toBeTruthy();
    expect(within(builtinRow).queryByRole("button", { name: "Delete" })).toBeNull();
    expect(within(pluginRow).queryByRole("button", { name: "Delete" })).toBeNull();

    fireEvent.click(within(customRow).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(del).toHaveBeenCalledWith(target(12)));
  });

  it("expand: shows last_error, logs, and run history without Reported state or script preview", async () => {
    const errored = scheduleRow({ last_error: "boom traceback" });
    transport.nodeSchedules.list.mockResolvedValue(snapshot([errored]));
    transport.nodeSchedules.logs.mockResolvedValue({ source: "latest", lines: ["log-line-1"] });
    transport.nodeSchedules.runs.mockResolvedValue([
      { id: 7, ran_at: "2026-06-29T09:00:00Z", ok: true, agent_id: 5, note: "did the thing" },
    ]);
    wrap(<SchedulesPanel />);
    await screen.findByText("custom-nightly");

    fireEvent.click(screen.getByRole("button", { name: "Expand" }));
    await waitFor(() => expect(screen.getByText("log-line-1")).toBeTruthy());
    expect(screen.getByText(/boom traceback/)).toBeTruthy();
    expect(screen.getByText(/did the thing/)).toBeTruthy();
    expect(screen.queryByText(/Last reported:/i)).toBeNull();
    expect(screen.queryByText("Script")).toBeNull();
    expect(transport.nodeSchedules.get.mock.calls).toEqual([]);
  });

  it("expand: an in-progress run renders as … (ok=null), an interrupted one as ✗", async () => {
    transport.nodeSchedules.list.mockResolvedValue(snapshot([SCHEDULE]));
    transport.nodeSchedules.logs.mockResolvedValue({ source: "none", lines: [] });
    transport.nodeSchedules.runs.mockResolvedValue([
      { id: 9, ran_at: "2026-06-30T09:00:00Z", ok: null, agent_id: null, note: null },
      { id: 8, ran_at: "2026-06-29T09:00:00Z", ok: false, agent_id: null, note: "interrupted" },
      { id: 7, ran_at: "2026-06-29T08:00:00Z", ok: true, agent_id: null, note: null },
    ]);
    wrap(<SchedulesPanel />);
    await screen.findByText("custom-nightly");
    fireEvent.click(screen.getByRole("button", { name: "Expand" }));
    await waitFor(() => expect(screen.getByText(/…/)).toBeTruthy());
    expect(screen.getByText(/interrupted/)).toBeTruthy();
  });

  it("does not refetch expanded schedule logs before 15 seconds", async () => {
    transport.nodeSchedules.list.mockResolvedValue(snapshot([SCHEDULE]));
    const logs = transport.nodeSchedules.logs.mockResolvedValue({ source: "none", lines: [] });
    transport.nodeSchedules.runs.mockResolvedValue([]);
    const view = wrap(<SchedulesPanel />);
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
    const second = scheduleRow({ id: 2, name: "linked-schedule" });
    transport.nodeSchedules.list.mockResolvedValue(snapshot([SCHEDULE, second]));
    transport.nodeSchedules.logs.mockResolvedValue({ source: "latest", lines: ["linked-log"] });
    transport.nodeSchedules.runs.mockResolvedValue([]);

    const browser = fakeBrowser({ href: "/control?schedule=2#schedules" });
    wrap(<SchedulesPanel />, browser);

    const linkedCell = await screen.findByText("linked-schedule");
    const row = linkedCell.closest("tr");
    expect(row?.getAttribute("data-highlighted")).toBe("true");
    expect(screen.getByLabelText<HTMLSelectElement>("Schedule scope").value).toBe("all");
    await waitFor(() => expect(screen.getByText("linked-log")).toBeTruthy());
    expect(browser.actions.scrolled.some((entry) => entry.target === row)).toBe(true);
  });

  it("ignores invalid ?schedule query parameters", async () => {
    transport.nodeSchedules.list.mockResolvedValue(snapshot([SCHEDULE]));
    const browser = fakeBrowser({ href: "/control?schedule=not-a-number#schedules" });
    wrap(<SchedulesPanel />, browser);

    const cell = await screen.findByText("custom-nightly");
    expect(cell.closest("tr")?.getAttribute("data-highlighted")).toBeNull();
    expect(transport.nodeSchedules.logs.mock.calls).toEqual([]);
  });

  it("expands and highlights the focusedScheduleId passed from the Settings modal", async () => {
    const second = scheduleRow({ id: 2, name: "modal-linked-schedule" });
    transport.nodeSchedules.list.mockResolvedValue(snapshot([SCHEDULE, second]));
    transport.nodeSchedules.logs.mockResolvedValue({ source: "latest", lines: ["modal-log"] });
    transport.nodeSchedules.runs.mockResolvedValue([]);

    wrap(<SchedulesPanel focusedScheduleId={2} />);

    const linkedCell = await screen.findByText("modal-linked-schedule");
    const row = linkedCell.closest("tr");
    expect(row?.getAttribute("data-highlighted")).toBe("true");
    await waitFor(() => expect(screen.getByText("modal-log")).toBeTruthy());
  });
});

describe("Schedule 3-state status", () => {
  it("shows only Enabled, Paused, and Host offline across backend states", async () => {
    const enabledStopped = scheduleRow({
      id: 1,
      name: "enabled-job",
      enabled: true,
      status: "stopped",
      placement_status: "ok",
    });
    const pausedRunning = scheduleRow({
      id: 2,
      name: "paused-job",
      enabled: false,
      status: "running",
      placement_status: "offline",
      placement_reason: "machine 'box' is offline",
    });
    const hostOffline = scheduleRow({
      id: 3,
      name: "offline-job",
      enabled: true,
      status: "error",
      placement_status: "offline",
      placement_reason: "machine 'main-mini' is offline (3 failed probes)",
    });
    transport.nodeSchedules.list.mockResolvedValue(snapshot([enabledStopped, pausedRunning, hostOffline]));
    transport.nodeSchedules.logs.mockResolvedValue({ source: "none", lines: [] });
    transport.nodeSchedules.runs.mockResolvedValue([]);
    wrap(<SchedulesPanel />);

    const enabledRow = (await screen.findByText("enabled-job")).closest("tr")!;
    expect(within(enabledRow).getByText("Enabled")).toBeTruthy();

    const pausedRow = screen.getByText("paused-job").closest("tr")!;
    expect(within(pausedRow).getByText("Paused")).toBeTruthy();
    expect(within(pausedRow).getByRole<HTMLButtonElement>("button", { name: "Run now" }).disabled).toBe(true);

    const offlineRow = screen.getByText("offline-job").closest("tr")!;
    const offlineBadge = within(offlineRow).getByText("Host offline");
    expect(offlineBadge.className).toContain("text-destructive");
    expect(offlineBadge.getAttribute("title")).toBe("machine 'main-mini' is offline (3 failed probes)");

    expect(screen.queryByText(/Needs attention|Stop unconfirmed|Start unconfirmed/i)).toBeNull();

    fireEvent.click(within(offlineRow).getByRole("button", { name: "Expand" }));
    expect(await screen.findByText("machine 'main-mini' is offline (3 failed probes)")).toBeTruthy();
  });
});

describe("Node mode multi-host schedules", () => {
  it("disambiguates colliding numeric IDs across hosts, routes controls by target, and shows unavailable_nodes", async () => {
    const airMachine = scheduleRow({
      id: 1,
      schedule_key: "laptop-air:machine::1",
      host: "laptop-air",
      scope: "machine",
      scope_agent: null,
      name: "air-machine-job",
      machine: "laptop-air",
      managed: true,
    });
    const miniMachine = scheduleRow({
      id: 1,
      schedule_key: "main-mini:machine::1",
      host: "main-mini",
      scope: "machine",
      scope_agent: null,
      name: "mini-machine-job",
      machine: "main-mini",
      managed: true,
    });
    const miniAgent = scheduleRow({
      id: 1,
      schedule_key: "main-mini:local_agent:019b0000-0000-7000-8000-0000000000aa:1",
      host: "main-mini",
      scope: "local_agent",
      scope_agent: "019b0000-0000-7000-8000-0000000000aa",
      name: "mini-agent-job",
      machine: "main-mini",
      managed: false,
    });
    const stopMock = vi.fn().mockResolvedValue({ ...miniMachine, enabled: false, status: "stopped" });
    const runNowMock = vi.fn().mockResolvedValue(airMachine);
    const deleteMock = vi.fn().mockResolvedValue({ status: "deleted" });
    const logsMock = vi.fn(({ host }: NodeScheduleTarget) =>
      Promise.resolve({ source: "latest", lines: [`log-from-${host}`] }),
    );
    const nodeSchedules: NodeSchedulesClient = {
      list: vi.fn().mockResolvedValue({
        observed_at: "2026-12-15T10:00:00Z",
        schedules: [airMachine, miniMachine, miniAgent],
        unavailable_nodes: ["orphan-node"],
        unavailable_scopes: [
          {
            host: "laptop-air",
            scope: "local_agent",
            scope_agent: "019b0000-0000-7000-8000-000000000001",
            agent_id: 1609,
            reason: "legacy schedules not imported: bad trigger",
          },
        ],
      }),
      get: vi.fn(),
      start: vi.fn().mockResolvedValue(airMachine),
      stop: stopMock,
      runNow: runNowMock,
      delete: deleteMock,
      runs: vi.fn().mockResolvedValue([]),
      logs: logsMock,
    };
    window.confirm = vi.fn(() => true);

    renderWithBrowser(
      <ApiProvider api={{ ...transport, nodeSchedules }}>
        <WallClockProvider wallNow={() => Date.now()}>
          <QueryClientProvider client={makeQc()}>
            <SchedulesPanel />
          </QueryClientProvider>
        </WallClockProvider>
      </ApiProvider>,
    );

    await screen.findByText("air-machine-job");
    expect(screen.getByText("mini-machine-job")).toBeTruthy();
    expect(screen.getByText("mini-agent-job")).toBeTruthy();
    const statuses = screen.getAllByRole("status").map((node) => node.textContent);
    expect(statuses[0]).toContain("orphan-node");
    expect(statuses[1]).toContain("laptop-air #1");
    expect(statuses[1]).toContain("legacy schedules not imported: bad trigger");

    const airRow = screen.getByText("air-machine-job").closest("tr")!;
    const miniRow = screen.getByText("mini-machine-job").closest("tr")!;
    const extRow = screen.getByText("mini-agent-job").closest("tr")!;

    expect(within(airRow).getByText("laptop-air")).toBeTruthy();
    expect(within(miniRow).getByText("main-mini")).toBeTruthy();
    expect(within(airRow).queryByRole("button", { name: "Delete" })).toBeNull();
    expect(within(extRow).getByRole("button", { name: "Delete" })).toBeTruthy();

    // Expanding airRow only loads and displays air logs, never colliding with miniRow id=1
    fireEvent.click(within(airRow).getByRole("button", { name: "Expand" }));
    await waitFor(() => expect(screen.getByText("log-from-laptop-air")).toBeTruthy());
    expect(screen.queryByText("log-from-main-mini")).toBeNull();
    expect(logsMock).toHaveBeenCalledWith(
      { host: "laptop-air", scope: "machine", id: 1, scope_agent: null },
      200,
      expect.any(AbortSignal),
    );

    // Stop miniMachine routes to main-mini target
    fireEvent.click(within(miniRow).getByRole("switch", { name: "Disable mini-machine-job" }));
    await waitFor(() =>
      expect(stopMock).toHaveBeenCalledWith({
        host: "main-mini",
        scope: "machine",
        id: 1,
        scope_agent: null,
      }),
    );

    // Run now airMachine routes to laptop-air target
    fireEvent.click(within(airRow).getByRole("button", { name: "Run now" }));
    await waitFor(() =>
      expect(runNowMock).toHaveBeenCalledWith({
        host: "laptop-air",
        scope: "machine",
        id: 1,
        scope_agent: null,
      }),
    );

    // Delete routes to the main-mini agent target
    fireEvent.click(within(extRow).getByRole("button", { name: "Delete" }));
    await waitFor(() =>
      expect(deleteMock).toHaveBeenCalledWith({
        host: "main-mini",
        scope: "local_agent",
        id: 1,
        scope_agent: "019b0000-0000-7000-8000-0000000000aa",
      }),
    );
  });
});
