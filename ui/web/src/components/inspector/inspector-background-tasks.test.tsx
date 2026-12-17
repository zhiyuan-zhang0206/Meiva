import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import type { BackgroundTask } from "@/lib/contracts/types";
import { useStore } from "@/lib/state/store";
import { ApiError } from "@/lib/transport/api";

import { InspectorPanel } from "./inspector-panel";
import {
  cleanupInspectorTest,
  getAgentInspectLive,
  getAgentShell,
  liveFixture,
  render,
  setupInspectorTest,
} from "./inspector-test-mock";

const shell: BackgroundTask = {
  task_id: "shell:5", kind: "shell", source: "platform", shell_session_id: 5, label: "Watch build", status: "running", inspectable: true,
};

beforeEach(async () => {
  await setupInspectorTest();
  getAgentInspectLive.mockImplementation((agentId) => Promise.resolve(liveFixture({
    agent_id: agentId,
    background_work: { tasks: [shell], shells_available: true },
  })));
});
afterEach(async () => {
  vi.useRealTimers();
  await cleanupInspectorTest();
});

it("toggles the inline shell tail pane on click with no standalone /shell/ link", async () => {
  getAgentShell.mockResolvedValue({
    agent_id: 1, session_id: 5, session_name: "Watch build", lines: ["Build ready"], uptime_seconds: 12, renewals: 0,
  });
  render(<InspectorPanel agentId={1} />);

  const trigger = await screen.findByRole("button", { name: /Watch build/ });
  expect(trigger.closest("[data-inspector-section]")?.getAttribute("data-inspector-section")).toBe("shells");
  expect(trigger.getAttribute("aria-expanded")).toBe("false");
  const shells = within(screen.getByRole("region", { name: "Background Shells" }));
  expect(shells.getByText("1")).toBeTruthy();
  expect(shells.getAllByRole("listitem")).toHaveLength(1);
  expect(shells.queryAllByRole("link")).toHaveLength(0);
  expect(getAgentShell).not.toHaveBeenCalled();

  fireEvent.click(trigger);
  expect(trigger.getAttribute("aria-expanded")).toBe("true");
  const pre = await screen.findByTestId("inline-shell-output");
  expect(pre.textContent).toBe("Build ready");
  expect(pre.className).toContain("max-h-64");
  expect(getAgentShell).toHaveBeenCalledWith(1, 5, 100, expect.any(AbortSignal));

  fireEvent.click(trigger);
  expect(trigger.getAttribute("aria-expanded")).toBe("false");
  expect(screen.queryByTestId("inline-shell-output")).toBeNull();
  expect(getAgentShell).toHaveBeenCalledTimes(1);
});

it("distinguishes shells with the same label by session ID before opening either", async () => {
  getAgentInspectLive.mockResolvedValue(liveFixture({
    background_work: {
      tasks: [shell, { ...shell, task_id: "shell:9", shell_session_id: 9 }],
      shells_available: true,
    },
  }));
  render(<InspectorPanel agentId={1} />);

  expect(await screen.findByRole("button", { name: /Watch build.*Shell · #5/ })).toBeTruthy();
  expect(screen.getByRole("button", { name: /Watch build.*Shell · #9/ })).toBeTruthy();
  expect(within(screen.getByRole("region", { name: "Background Shells" })).queryAllByRole("link")).toHaveLength(0);
  expect(getAgentShell).not.toHaveBeenCalled();
});

it("shows loading state and cancels an in-flight shell capture on collapse", async () => {
  let captureSignal: AbortSignal | undefined;
  getAgentShell.mockImplementation((_agent, _session, _lines, signal) => {
    captureSignal = signal;
    return new Promise(() => undefined);
  });
  render(<InspectorPanel agentId={1} />);

  const trigger = await screen.findByRole("button", { name: /Watch build/ });
  fireEvent.click(trigger);
  expect(await screen.findByText("Loading output…")).toBeTruthy();
  await waitFor(() => expect(captureSignal).toBeDefined());

  fireEvent.click(trigger);
  await waitFor(() => expect(captureSignal?.aborted).toBe(true));
  expect(screen.queryByText("Loading output…")).toBeNull();
  expect(getAgentShell).toHaveBeenCalledTimes(1);
});

it("polls every 3s while expanded, supports manual refresh, and stops polling when collapsed", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  let tick = 0;
  getAgentShell.mockImplementation(() => {
    tick += 1;
    return Promise.resolve({
      agent_id: 1,
      session_id: 5,
      session_name: "Watch build",
      lines: [`line-${tick}`],
      uptime_seconds: 12 + tick * 3,
      renewals: 0,
    });
  });
  render(<InspectorPanel agentId={1} />);

  const trigger = await screen.findByRole("button", { name: /Watch build/ });
  fireEvent.click(trigger);
  expect((await screen.findByTestId("inline-shell-output")).textContent).toBe("line-1");
  expect(getAgentShell).toHaveBeenCalledTimes(1);

  await act(async () => {
    await vi.advanceTimersByTimeAsync(3_000);
  });
  await waitFor(() => expect(getAgentShell).toHaveBeenCalledTimes(2));
  expect(screen.getByTestId("inline-shell-output").textContent).toBe("line-2");

  fireEvent.click(screen.getByRole("button", { name: "Refresh output" }));
  await waitFor(() => expect(getAgentShell).toHaveBeenCalledTimes(3));
  expect(screen.getByTestId("inline-shell-output").textContent).toBe("line-3");

  fireEvent.click(trigger);
  expect(screen.queryByTestId("inline-shell-output")).toBeNull();
  await act(async () => {
    await vi.advanceTimersByTimeAsync(6_000);
  });
  expect(getAgentShell).toHaveBeenCalledTimes(3);
});

it("sticks to bottom on new output unless the user scrolled up", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  let lines = ["line-1", "line-2"];
  getAgentShell.mockImplementation(() => Promise.resolve({
    agent_id: 1, session_id: 5, session_name: "Watch build", lines, uptime_seconds: 12, renewals: 0,
  }));
  render(<InspectorPanel agentId={1} />);

  fireEvent.click(await screen.findByRole("button", { name: /Watch build/ }));
  const pre = await screen.findByTestId("inline-shell-output");

  let scrollHeight = 500;
  Object.defineProperty(pre, "clientHeight", { configurable: true, value: 200 });
  Object.defineProperty(pre, "scrollHeight", { configurable: true, get: () => scrollHeight });

  lines = ["line-1", "line-2", "line-3"];
  scrollHeight = 600;
  await act(async () => {
    await vi.advanceTimersByTimeAsync(3_000);
  });
  await waitFor(() => expect(pre.textContent).toContain("line-3"));
  expect(pre.scrollTop).toBe(600);

  pre.scrollTop = 100;
  fireEvent.scroll(pre);

  lines = ["line-1", "line-2", "line-3", "line-4"];
  scrollHeight = 700;
  await act(async () => {
    await vi.advanceTimersByTimeAsync(3_000);
  });
  await waitFor(() => expect(pre.textContent).toContain("line-4"));
  expect(pre.scrollTop).toBe(100);
});

it("renders empty output and maps HTTP error statuses cleanly", async () => {
  getAgentShell.mockResolvedValueOnce({
    agent_id: 1, session_id: 5, session_name: "Watch build", lines: [], uptime_seconds: 12, renewals: 0,
  });
  render(<InspectorPanel agentId={1} />);

  const trigger = await screen.findByRole("button", { name: /Watch build/ });
  fireEvent.click(trigger);
  expect(await screen.findByText("No output")).toBeTruthy();

  getAgentShell.mockRejectedValueOnce(new ApiError(404, "not found"));
  fireEvent.click(screen.getByRole("button", { name: "Refresh output" }));
  expect(await screen.findByText("This task’s output has expired")).toBeTruthy();

  getAgentShell.mockRejectedValueOnce(new ApiError(503, "offline"));
  fireEvent.click(screen.getByRole("button", { name: "Refresh output" }));
  expect(await screen.findByText("The task host is offline")).toBeTruthy();

  getAgentShell.mockRejectedValueOnce(new ApiError(403, "forbidden"));
  fireEvent.click(screen.getByRole("button", { name: "Refresh output" }));
  expect(await screen.findByText("You don’t have access to this task")).toBeTruthy();

  getAgentShell.mockRejectedValueOnce(new Error("capture failed"));
  fireEvent.click(screen.getByRole("button", { name: "Refresh output" }));
  expect(await screen.findByText("Failed to load")).toBeTruthy();
});

it("keeps last captured output visible when a background refresh fails", async () => {
  getAgentShell
    .mockResolvedValueOnce({
      agent_id: 1, session_id: 5, session_name: "Watch build", lines: ["last good line"], uptime_seconds: 12, renewals: 0,
    })
    .mockRejectedValueOnce(new ApiError(503, "offline"));
  render(<InspectorPanel agentId={1} />);

  fireEvent.click(await screen.findByRole("button", { name: /Watch build/ }));
  expect((await screen.findByTestId("inline-shell-output")).textContent).toBe("last good line");

  fireEvent.click(screen.getByRole("button", { name: "Refresh output" }));
  expect(await screen.findByText("The task host is offline")).toBeTruthy();
  expect(screen.getByTestId("inline-shell-output").textContent).toBe("last good line");
});

it("lists active sub-agents without status dots and summarizes why each is active", async () => {
  const worker = {
    id: 12, source: "platform" as const, label: "Watch logs", status: "idling" as const, harness: "codex" as const,
    last_active_at: "2026-11-30T08:58:00Z", active_shells_count: 2, active_schedules_count: 0, active_workers_count: 0,
  };
  getAgentInspectLive.mockResolvedValue(liveFixture({
    schedules: [{
      id: 1, source: "platform", name: "Daily report", enabled: true, status: "scheduled", trigger_kind: "every",
      interval_seconds: 3600, host_agent_id: 1, machine: "test-host", placement_status: "ok",
    }],
    background_work: {
      tasks: [shell], shells_available: true,
      meiva_workers: [
        worker,
        { ...worker, id: 25, label: "Build checks", status: "running", active_shells_count: 0, active_schedules_count: 0, active_workers_count: 0 },
        { ...worker, id: 31, label: "Nightly sync", status: "idling", harness: "meiva" as const, active_shells_count: 0, active_schedules_count: 1, active_workers_count: 1 },
      ],
    },
  }));
  render(<InspectorPanel agentId={1} />);

  const active = await screen.findByRole("link", { name: /#25 · Build checks/ });
  expect(active.getAttribute("href")).toBe("/?agent_id=25");
  const region = screen.getByRole("region", { name: "Sub-Agents" });
  const section = within(region);
  expect(section.getByText("3")).toBeTruthy();
  expect(section.getAllByRole("link").map((link) => link.getAttribute("href")))
    .toEqual(["/?agent_id=25", "/?agent_id=12", "/?agent_id=31"]);
  expect(region.querySelectorAll("[role='img']")).toHaveLength(0);
  expect(region.querySelectorAll(".bg-sky-500")).toHaveLength(0);
  expect(region.querySelectorAll("button")).toHaveLength(0);

  expect(active.querySelector('[data-testid="working-ring"]')).not.toBeNull();
  expect(within(active).getByText("Working")).toBeTruthy();
  expect(within(active).getByText("Codex")).toBeTruthy();
  expect(active.querySelectorAll("svg")).toHaveLength(0);

  const shelled = screen.getByRole("link", { name: /#12 · Watch logs/ });
  expect(shelled.querySelector('[data-testid="working-ring"]')).toBeNull();
  expect(within(shelled).getByText("Codex")).toBeTruthy();
  const shellsBadge = within(shelled).getByTitle("2 running shells");
  expect(shellsBadge.querySelector("svg.lucide-square-terminal")).toBeTruthy();
  expect(shellsBadge.querySelector("span[aria-hidden]")).toBeNull();
  expect(within(shellsBadge).queryByText("2")).toBeNull();
  expect(within(shellsBadge).getByText("2 running shells").classList.contains("sr-only")).toBe(true);

  const scheduled = screen.getByRole("link", { name: /#31 · Nightly sync/ });
  expect(scheduled.querySelector('[data-testid="working-ring"]')).toBeNull();
  expect(within(scheduled).getByText("Meiva")).toBeTruthy();
  const scheduleBadge = within(scheduled).getByTitle("1 active schedule");
  expect(scheduleBadge.querySelector("svg.lucide-clock")).toBeTruthy();
  expect(scheduleBadge.querySelector("span[aria-hidden]")).toBeNull();
  expect(within(scheduleBadge).queryByText("1")).toBeNull();
  expect(within(scheduleBadge).getByText("1 active schedule").classList.contains("sr-only")).toBe(true);
  expect(within(within(scheduled).getByTitle("1 active sub-agent")).getByText("1")).toBeTruthy();

  expect(Array.from(document.querySelectorAll("[data-inspector-section]"), (el) =>
    el.getAttribute("data-inspector-section"),
  )).toEqual(["shells", "subagents", "schedules"]);
});

it("renders read-only harness background work alongside platform items across all three sections", async () => {
  getAgentInspectLive.mockResolvedValue(liveFixture({
    schedules: [
      {
        id: 10,
        source: "platform",
        name: "Platform cron",
        enabled: true,
        status: "scheduled",
        trigger_kind: "cron",
        cron_expr: "0 * * * *",
        host_agent_id: 1,
        machine: "test-host",
        placement_status: "ok",
        next_launch_at: new Date(Date.now() + 600_000).toISOString(),
      },
      {
        id: null,
        external_id: "sched-1",
        source: "harness",
        harness: "antigravity",
        name: "Poll CI in 5m",
        enabled: true,
        status: "scheduled",
        trigger_kind: "at",
        host_agent_id: 1,
        machine: "test-host",
        placement_status: "ok",
        next_launch_at: new Date(Date.now() + 300_000).toISOString(),
      },
    ],
    background_work: {
      shells_available: true,
      tasks: [
        shell,
        {
          task_id: "harness:task-7128",
          kind: "shell",
          source: "harness",
          harness: "antigravity",
          status: "running",
          label: "pnpm test --watch",
          started_at: new Date(Date.now() - 125_000).toISOString(),
          inspectable: false,
          shell_session_id: null,
        },
      ],
      meiva_workers: [
        {
          id: 25,
          source: "platform",
          label: "Platform worker",
          status: "running",
          harness: "codex",
          last_active_at: new Date(Date.now() - 60_000).toISOString(),
          active_shells_count: 0,
          active_schedules_count: 0,
          active_workers_count: 0,
        },
        {
          id: null,
          external_id: "conv-abc",
          source: "harness",
          label: "Codebase Researcher",
          status: "running",
          harness: "antigravity",
          started_at: new Date(Date.now() - 30_000).toISOString(),
          last_active_at: new Date(Date.now() - 30_000).toISOString(),
          active_shells_count: 0,
          active_schedules_count: 0,
          active_workers_count: 2,
        },
        {
          id: null,
          external_id: "conv-leaf",
          source: "harness",
          label: "Leaf Worker",
          status: "running",
          harness: "antigravity",
          started_at: new Date(Date.now() - 10_000).toISOString(),
          last_active_at: new Date(Date.now() - 10_000).toISOString(),
          active_shells_count: 0,
          active_schedules_count: 0,
          active_workers_count: 0,
        },
      ],
    },
  }));
  render(<InspectorPanel agentId={1} />);

  const shellsRegion = await screen.findByRole("region", { name: "Background Shells" });
  expect(within(shellsRegion).getByText("2")).toBeTruthy();
  expect(within(shellsRegion).getAllByRole("listitem")).toHaveLength(2);
  expect(within(shellsRegion).getAllByRole("button")).toHaveLength(1);
  expect(within(shellsRegion).queryAllByRole("link")).toHaveLength(0);
  const harnessCmdTitle = within(shellsRegion).getByText("pnpm test --watch");
  expect(harnessCmdTitle.closest("li")?.querySelector('[data-testid="working-ring"]')).not.toBeNull();
  expect(harnessCmdTitle.closest("a")).toBeNull();
  expect(harnessCmdTitle.closest("button")).toBeNull();
  expect(within(shellsRegion).getByText("Shell · Antigravity")).toBeTruthy();

  const workersRegion = screen.getByRole("region", { name: "Sub-Agents" });
  expect(within(workersRegion).getByText("3")).toBeTruthy();
  expect(within(workersRegion).getAllByRole("listitem")).toHaveLength(3);
  expect(within(workersRegion).getAllByRole("link").map((link) => link.getAttribute("href")))
    .toEqual(["/?agent_id=25"]);
  const harnessWorkerTitle = within(workersRegion).getByText("Codebase Researcher");
  expect(harnessWorkerTitle.closest("li")?.querySelector('[data-testid="working-ring"]')).not.toBeNull();
  expect(harnessWorkerTitle.closest("a")).toBeNull();
  const harnessWorkerRow = harnessWorkerTitle.closest("li")!;
  const grandchildrenBadge = within(harnessWorkerRow).getByTitle("2 active sub-agents");
  expect(grandchildrenBadge.querySelector("svg.lucide-bot")).toBeTruthy();
  expect(within(grandchildrenBadge).getByText("2")).toBeTruthy();
  expect(harnessWorkerRow.querySelectorAll("button")).toHaveLength(0);
  const leafWorkerRow = within(workersRegion).getByText("Leaf Worker").closest("li")!;
  expect(leafWorkerRow.querySelectorAll("svg")).toHaveLength(0);
  expect(within(workersRegion).getAllByText("Antigravity session")).toHaveLength(2);

  const schedulesRegion = screen.getByRole("region", { name: "Schedules" });
  expect(within(schedulesRegion).getByText("2")).toBeTruthy();
  expect(within(schedulesRegion).getAllByRole("listitem")).toHaveLength(2);
  const platformScheduleBtn = within(schedulesRegion).getByText("Platform cron").closest("button")!;
  fireEvent.click(platformScheduleBtn);
  expect(useStore.getState().settingsModal).toEqual({
    open: true,
    anchor: "schedules",
    scheduleId: 10,
  });
  const harnessSchedTitle = within(schedulesRegion).getByText("Poll CI in 5m");
  expect(harnessSchedTitle.closest("button")).toBeNull();
  expect(harnessSchedTitle.closest("a")).toBeNull();
  expect(within(schedulesRegion).getByTestId("schedule-source-harness").textContent).toBe("Antigravity");
  expect(within(schedulesRegion).queryByTestId("schedule-scope-cluster")).toBeNull();
});
