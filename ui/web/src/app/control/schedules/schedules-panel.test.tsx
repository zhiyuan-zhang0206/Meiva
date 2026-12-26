import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { FakeBrowser } from "@/lib/browser/testing";
import type { NodeSchedulesSnapshot, NodeScheduleTarget, ScheduleSummary } from "@/lib/contracts/types";
import type { NodeSchedulesClient } from "@/lib/transport/api";
import { ApiProvider, PageProvider, WallClockProvider } from "@/lib/transport/transport-context";
import { FakePage } from "@/lib/transport/tests/fake-page";
import { fakePagePort } from "@/test-support/page";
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
  action: "script",
  enabled: true,
  status: "scheduled",
  last_error: null,
  created_at: "2026-06-01T00:00:00Z",
  updated_at: "2026-06-29T09:00:00Z",
  scope_alias: null,
  created_by_agent_uuid: null,
  created_by_alias: null,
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
  return { observed_at: "2026-06-29T09:00:00Z", schedules, unavailable_hosts: [], unavailable_scopes: [] };
}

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
    <PageProvider page={fakePagePort(new FakePage())}>
      <WallClockProvider wallNow={() => Date.now()}>
        <QueryClientProvider client={makeQc()}>{ui}</QueryClientProvider>
      </WallClockProvider>
    </PageProvider>,
    browser === undefined ? {} : { browser },
  );
}

describe("SchedulesPanel", () => {
  it("reads the schedules again when a Host says they changed", async () => {
    let changed: ((kind: "schedules" | "notifications") => void) | undefined;
    transport.liveChat.followList.mockImplementation((...args: never[]) => {
      changed = (args[0] as { changed: typeof changed }).changed;
      return { update: () => undefined, close: () => undefined };
    });
    transport.nodeSchedules.list.mockResolvedValue(snapshot([SCHEDULE]));
    wrap(<ApiProvider api={transport}><SchedulesPanel /></ApiProvider>);
    await screen.findByText("custom-nightly");
    transport.nodeSchedules.list.mockResolvedValue(snapshot([scheduleRow({ name: "renamed-nightly" })]));
    act(() => changed?.("schedules"));
    await screen.findByText("renamed-nightly");
  });

  it("switch toggles an enabled schedule off and a paused schedule on", async () => {
    const paused = scheduleRow({
      id: 2,
      name: "memory-arbiter",
      enabled: false,
      status: "stopped",
    });
    transport.nodeSchedules.list.mockResolvedValue(snapshot([SCHEDULE, paused]));
    const stop = transport.nodeSchedules.stop.mockResolvedValue({ ...SCHEDULE, enabled: false });
    const start = transport.nodeSchedules.start.mockResolvedValue({ ...SCHEDULE, id: 2, enabled: true });
    wrap(<SchedulesPanel />);

    await screen.findByText("memory-arbiter");
    fireEvent.click(screen.getByRole("switch", { name: "Disable custom-nightly" }));
    await waitFor(() => expect(stop).toHaveBeenCalledWith(target(12)));

    fireEvent.click(screen.getByRole("switch", { name: "Enable memory-arbiter" }));
    await waitFor(() => expect(start).toHaveBeenCalledWith(target(2)));
  });

  it("delete: a declined confirmation deletes nothing", async () => {
    transport.nodeSchedules.list.mockResolvedValue(snapshot([SCHEDULE]));
    const remove = transport.nodeSchedules.delete.mockResolvedValue({ status: "deleted" });
    const confirm = vi.fn().mockReturnValueOnce(false).mockReturnValue(true);
    window.confirm = confirm;
    wrap(<SchedulesPanel />);

    await screen.findByText("custom-nightly");
    const button = screen.getByRole("button", { name: "Delete" });
    fireEvent.click(button);
    fireEvent.click(button);

    // Only the confirmed second click reaches the host.
    await waitFor(() => expect(remove).toHaveBeenCalledWith(target(12)));
    expect(remove).toHaveBeenCalledTimes(1);
    expect(confirm).toHaveBeenCalledTimes(2);
  });

  it("run now: calls runNow when enabled and is disabled when paused", async () => {
    const paused = scheduleRow({
      id: 2,
      name: "paused-job",
      enabled: false,
      status: "stopped",
    });
    transport.nodeSchedules.list.mockResolvedValue(snapshot([SCHEDULE, paused]));
    const restart = transport.nodeSchedules.runNow.mockResolvedValue(SCHEDULE);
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

  it("shows an inline error with Retry on cold load failure and recovers on retry", async () => {
    transport.nodeSchedules.list
      .mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValueOnce(snapshot([SCHEDULE]));
    wrap(<SchedulesPanel />);

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("Could not load schedules.");
    expect(alert.textContent).not.toContain("retrying");

    fireEvent.click(within(alert).getByRole("button", { name: "Retry" }));
    await screen.findByText("custom-nightly");
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("keeps cached schedules visible silently when a background refresh fails", async () => {
    let changed: ((kind: "schedules" | "notifications") => void) | undefined;
    transport.liveChat.followList.mockImplementation((...args: never[]) => {
      changed = (args[0] as { changed: typeof changed }).changed;
      return { update: () => undefined, close: () => undefined };
    });
    const list = vi.fn<NodeSchedulesClient["list"]>()
      .mockResolvedValueOnce(snapshot([SCHEDULE]))
      .mockRejectedValueOnce(new Error("transient blip"));
    wrap(<ApiProvider api={{ ...transport, nodeSchedules: { ...transport.nodeSchedules, list } }}><SchedulesPanel /></ApiProvider>);

    await screen.findByText("custom-nightly");
    act(() => changed?.("schedules"));
    await waitFor(() => expect(list).toHaveBeenCalledTimes(2));

    expect(screen.getByText("custom-nightly")).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("renders truthful schedule status labels for running, paused, scheduled, and stopped", async () => {
    const running = scheduleRow({ id: 1, name: "running-job", enabled: true, status: "running" });
    const paused = scheduleRow({
      id: 2,
      name: "engine-paused-job",
      enabled: true,
      status: "paused",
      last_error: "RuntimeError: scope frozen for transfer",
    });
    const scheduled = scheduleRow({ id: 3, name: "scheduled-job", enabled: true, status: "scheduled" });
    const stopped = scheduleRow({ id: 4, name: "stopped-job", enabled: false, status: "stopped" });
    const runningAfterDisable = scheduleRow({
      id: 5,
      name: "finishing-job",
      enabled: false,
      status: "running",
    });
    const unknown = scheduleRow({ id: 6, name: "unknown-job", enabled: true, status: "drift" });
    transport.nodeSchedules.list.mockResolvedValue(
      snapshot([running, paused, scheduled, stopped, runningAfterDisable, unknown]),
    );
    wrap(<SchedulesPanel />);

    await screen.findByText("running-job");
    expect(within(screen.getByText("running-job").closest("tr")!).getByText("Running")).toBeTruthy();
    const pausedBadge = within(screen.getByText("engine-paused-job").closest("tr")!).getByText("Paused");
    expect(pausedBadge.getAttribute("title")).toBe("RuntimeError: scope frozen for transfer");
    expect(within(screen.getByText("scheduled-job").closest("tr")!).getByText("Scheduled")).toBeTruthy();
    expect(within(screen.getByText("stopped-job").closest("tr")!).getByText("Stopped")).toBeTruthy();
    expect(within(screen.getByText("finishing-job").closest("tr")!).getByText("Running")).toBeTruthy();
    expect(within(screen.getByText("unknown-job").closest("tr")!).getByText("Unknown (drift)")).toBeTruthy();
  });

  it("distinguishes loading, empty, and retryable error states in ScheduleDetail runs and logs", async () => {
    let resolveRuns: ((rows: { id: number; ran_at: string; ok: boolean | null; note: string | null }[]) => void) | undefined;
    let resolveLogs: ((view: { source: string; lines: string[] }) => void) | undefined;
    const runs = vi.fn<NodeSchedulesClient["runs"]>()
      .mockImplementationOnce(() => new Promise((resolve) => { resolveRuns = resolve; }))
      .mockRejectedValueOnce(new Error("runs down"))
      .mockResolvedValueOnce([]);
    const logs = vi.fn<NodeSchedulesClient["logs"]>()
      .mockImplementationOnce(() => new Promise((resolve) => { resolveLogs = resolve; }))
      .mockRejectedValueOnce(new Error("logs down"))
      .mockResolvedValueOnce({ source: "latest", lines: [] });
    transport.nodeSchedules.list.mockResolvedValue(snapshot([SCHEDULE]));
    wrap(
      <ApiProvider api={{ ...transport, nodeSchedules: { ...transport.nodeSchedules, runs, logs } }}>
        <SchedulesPanel />
      </ApiProvider>,
    );

    await screen.findByText("custom-nightly");
    const row = screen.getByText("custom-nightly").closest("tr")!;
    fireEvent.click(within(row).getByRole("button", { name: "Expand" }));

    // While loading: spinners show, empty copy and (0) count do not appear.
    expect(await screen.findByLabelText("Loading run history")).toBeTruthy();
    expect(screen.getByLabelText("Loading logs")).toBeTruthy();
    expect(screen.queryByText("No runs recorded yet")).toBeNull();
    expect(screen.queryByText("No logs recorded yet")).toBeNull();
    expect(screen.queryByText("Run history (0)")).toBeNull();

    // First round resolves to empty results, which render explicit empty states.
    act(() => {
      resolveRuns?.([]);
      resolveLogs?.({ source: "latest", lines: [] });
    });
    expect(await screen.findByText("No runs recorded yet")).toBeTruthy();
    expect(screen.getByText("No logs recorded yet")).toBeTruthy();
    expect(screen.getByText("Run history (0)")).toBeTruthy();

    // Collapse and remount with a fresh QueryClient to verify cold Tier 1 errors + Retry.
    cleanup();
    wrap(
      <ApiProvider api={{ ...transport, nodeSchedules: { ...transport.nodeSchedules, runs, logs } }}>
        <SchedulesPanel />
      </ApiProvider>,
    );
    await screen.findByText("custom-nightly");
    fireEvent.click(
      within(screen.getByText("custom-nightly").closest("tr")!).getByRole("button", { name: "Expand" }),
    );

    const alerts = await screen.findAllByRole("alert");
    expect(alerts).toHaveLength(2);
    const runsAlert = alerts.find((el) => el.textContent.includes("Could not load run history."));
    const logsAlert = alerts.find((el) => el.textContent.includes("Could not load logs."));
    expect(runsAlert).toBeTruthy();
    expect(logsAlert).toBeTruthy();
    expect(screen.queryByText("No runs recorded yet")).toBeNull();
    expect(screen.queryByText("No logs recorded yet")).toBeNull();
    expect(screen.queryByText("Run history (0)")).toBeNull();

    fireEvent.click(within(runsAlert!).getByRole("button", { name: "Retry" }));
    fireEvent.click(within(logsAlert!).getByRole("button", { name: "Retry" }));

    expect(await screen.findByText("No runs recorded yet")).toBeTruthy();
    expect(await screen.findByText("No logs recorded yet")).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("keeps cached runs and logs visible silently when a background refresh fails", async () => {
    let changed: ((kind: "schedules" | "notifications") => void) | undefined;
    transport.liveChat.followList.mockImplementation((...args: never[]) => {
      changed = (args[0] as { changed: typeof changed }).changed;
      return { update: () => undefined, close: () => undefined };
    });
    const runs = vi.fn<NodeSchedulesClient["runs"]>()
      .mockResolvedValueOnce([{ id: 7, ran_at: "2026-06-29T08:00:00Z", ok: true, note: "ok-run" }])
      .mockRejectedValueOnce(new Error("runs blip"));
    const logs = vi.fn<NodeSchedulesClient["logs"]>()
      .mockResolvedValueOnce({ source: "latest", lines: ["cached-log-line"] })
      .mockRejectedValueOnce(new Error("logs blip"));
    transport.nodeSchedules.list.mockResolvedValue(snapshot([SCHEDULE]));
    wrap(
      <ApiProvider api={{ ...transport, nodeSchedules: { ...transport.nodeSchedules, runs, logs } }}>
        <SchedulesPanel />
      </ApiProvider>,
    );

    await screen.findByText("custom-nightly");
    fireEvent.click(
      within(screen.getByText("custom-nightly").closest("tr")!).getByRole("button", { name: "Expand" }),
    );
    expect(await screen.findByText(/ok-run/)).toBeTruthy();
    expect(screen.getByText("cached-log-line")).toBeTruthy();

    act(() => changed?.("schedules"));
    await waitFor(() => {
      expect(runs).toHaveBeenCalledTimes(2);
      expect(logs).toHaveBeenCalledTimes(2);
    });
    expect(screen.getByText(/ok-run/)).toBeTruthy();
    expect(screen.getByText("cached-log-line")).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
  });

});

describe("Node mode multi-host schedules", () => {
  it("disambiguates colliding numeric IDs across hosts, routes controls by target, and shows unavailable_hosts", async () => {
    const airMachine = scheduleRow({
      id: 1,
      schedule_key: "laptop-air:machine::1",
      host: "laptop-air",
      scope: "machine",
      scope_agent: null,
      name: "air-machine-job",
    });
    const miniMachine = scheduleRow({
      id: 1,
      schedule_key: "main-mini:machine::1",
      host: "main-mini",
      scope: "machine",
      scope_agent: null,
      name: "mini-machine-job",
    });
    const miniAgent = scheduleRow({
      id: 1,
      schedule_key: "main-mini:local_agent:019b0000-0000-7000-8000-0000000000aa:1",
      host: "main-mini",
      scope: "local_agent",
      scope_agent: "019b0000-0000-7000-8000-0000000000aa",
      name: "mini-agent-job",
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
        unavailable_hosts: ["orphan-node"],
        unavailable_scopes: [
          {
            host: "laptop-air",
            scope: "local_agent",
            scope_agent: "019b0000-0000-7000-8000-000000000001",
            agent_id: 1109,
            reason: "legacy schedules not imported: bad trigger",
          },
        ],
      }),
      start: vi.fn().mockResolvedValue(airMachine),
      stop: stopMock,
      runNow: runNowMock,
      delete: deleteMock,
      runs: vi.fn().mockResolvedValue([]),
      logs: logsMock,
    };
    window.confirm = vi.fn(() => true);

    renderWithBrowser(
      <PageProvider page={fakePagePort(new FakePage())}>
        <ApiProvider api={{ ...transport, nodeSchedules }}>
          <WallClockProvider wallNow={() => Date.now()}>
            <QueryClientProvider client={makeQc()}>
              <SchedulesPanel />
            </QueryClientProvider>
          </WallClockProvider>
        </ApiProvider>
      </PageProvider>,
    );

    await screen.findByText("air-machine-job");
    expect(screen.getByText("mini-machine-job")).toBeTruthy();
    expect(screen.getByText("mini-agent-job")).toBeTruthy();
    const statuses = screen.getAllByRole("status").map((node) => node.textContent);
    expect(statuses[0]).toContain("orphan-node");
    expect(statuses[1]).toContain("laptop-air #1109");
    expect(statuses[1]).toContain("legacy schedules not imported: bad trigger");

    const airRow = screen.getByText("air-machine-job").closest("tr")!;
    const miniRow = screen.getByText("mini-machine-job").closest("tr")!;
    const extRow = screen.getByText("mini-agent-job").closest("tr")!;

    expect(within(airRow).getByText("laptop-air")).toBeTruthy();
    expect(within(miniRow).getByText("main-mini")).toBeTruthy();
    expect(within(airRow).getByRole("button", { name: "Delete" })).toBeTruthy();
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
