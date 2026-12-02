import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it } from "vitest";

import type { BackgroundTask } from "@/lib/contracts/types";
import { useStore } from "@/lib/state/store";


import { InspectorPanel } from "./inspector-panel";
import {
  cleanupInspectorTest,
  getAgentInspectLive,
  getAgentShell,
  getBackgroundTask,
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
    background_work: { tasks: [
      shell,
    ], shells_available: true },
  })));
});
afterEach(cleanupInspectorTest);

it("exposes the shell monitor before opening the requested output preview", async () => {
  getBackgroundTask.mockResolvedValue({ kind: "shell", task: shell, shell_session_id: 5 });
  getAgentShell.mockResolvedValue({
    agent_id: 1, session_id: 5, session_name: "Watch build", lines: ["Build ready"], uptime_seconds: 12, renewals: 0,
  });
  render(<InspectorPanel agentId={1} />);

  const trigger = await screen.findByRole("button", { name: /Watch build/ });
  expect(trigger.closest("[data-inspector-section]")?.getAttribute("data-inspector-section")).toBe("shells");
  const shells = within(screen.getByRole("region", { name: "Background Shells" }));
  expect(shells.getByText("1")).toBeTruthy();
  expect(shells.getAllByRole("listitem")).toHaveLength(1);
  const monitor = screen.getByRole("link", { name: "Open shell monitor #5" });
  expect(monitor.getAttribute("href")).toBe("/shell/1/5");
  expect(monitor.closest("li")).toBe(trigger.closest("li"));
  expect(monitor.closest("button")).toBeNull();
  expect(getBackgroundTask).not.toHaveBeenCalled();
  expect(getAgentShell).not.toHaveBeenCalled();

  fireEvent.click(trigger);
  expect(await screen.findByText("Build ready")).toBeTruthy();
  expect(getBackgroundTask).toHaveBeenCalledWith(1, shell.task_id, expect.any(AbortSignal));
  expect(screen.getByRole("link", { name: "Open shell monitor #5" }).getAttribute("href")).toBe("/shell/1/5");
  fireEvent.click(trigger);
  expect(screen.queryByText("Build ready")).toBeNull();
  expect(getBackgroundTask).toHaveBeenCalledTimes(1);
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
  expect(screen.getByRole("link", { name: "Open shell monitor #5" }).getAttribute("href")).toBe("/shell/1/5");
  expect(screen.getByRole("link", { name: "Open shell monitor #9" }).getAttribute("href")).toBe("/shell/1/9");
  expect(getBackgroundTask).not.toHaveBeenCalled();
  expect(getAgentShell).not.toHaveBeenCalled();
});

it("shows the monitor link during capture and cancels capture on close", async () => {
  let captureSignal: AbortSignal | undefined;
  getBackgroundTask.mockResolvedValue({ kind: "shell", task: shell, shell_session_id: 5 });
  getAgentShell.mockImplementation((_agent, _session, _lines, signal) => {
    captureSignal = signal;
    return new Promise(() => undefined);
  });
  render(<InspectorPanel agentId={1} />);

  const trigger = await screen.findByRole("button", { name: /Watch build/ });
  fireEvent.click(trigger);
  const monitor = await screen.findByRole("link", { name: "Open shell monitor #5" });
  expect(monitor.getAttribute("href")).toBe("/shell/1/5");
  expect(screen.getByText("Loading output…")).toBeTruthy();
  await waitFor(() => expect(captureSignal).toBeDefined());
  fireEvent.click(trigger);
  await waitFor(() => expect(captureSignal?.aborted).toBe(true));
  expect(screen.getByRole("link", { name: "Open shell monitor #5" })).toBe(monitor);
});

it("keeps the shell monitor link when output capture fails", async () => {
  getBackgroundTask.mockResolvedValue({ kind: "shell", task: shell, shell_session_id: 5 });
  getAgentShell.mockRejectedValue(new Error("capture failed"));
  render(<InspectorPanel agentId={1} />);

  fireEvent.click(await screen.findByRole("button", { name: /Watch build/ }));

  expect(await screen.findByText("Failed to load")).toBeTruthy();
  expect(screen.getByRole("link", { name: "Open shell monitor #5" }).getAttribute("href")).toBe("/shell/1/5");
  expect(getAgentShell).toHaveBeenCalledTimes(1);
});

it("cancels an in-flight shell detail when the row is closed", async () => {
  let detailSignal: AbortSignal | undefined;
  getBackgroundTask.mockImplementation((_agent, _task, signal) => {
    detailSignal = signal;
    return new Promise(() => undefined);
  });
  render(<InspectorPanel agentId={1} />);
  const trigger = await screen.findByRole("button", { name: /Watch build/ });
  fireEvent.click(trigger);
  await waitFor(() => expect(detailSignal).toBeDefined());
  fireEvent.click(trigger);
  await waitFor(() => expect(detailSignal?.aborted).toBe(true));
  expect(screen.queryByText("Loading output…")).toBeNull();
  expect(getBackgroundTask).toHaveBeenCalledTimes(1);
});

it("lists active sub-agents without status dots and summarizes why each is active", async () => {
  const worker = {
    id: 12, source: "platform" as const, label: "Watch logs", status: "idling" as const, harness: "codex" as const,
    last_active_at: "2026-11-30T08:58:00Z", active_shells_count: 2, active_schedules_count: 0, active_workers_count: 0,
  };
  getAgentInspectLive.mockResolvedValue(liveFixture({
    schedules: [{
      id: 1, source: "platform", name: "Daily report", enabled: true, status: "scheduled", trigger_kind: "every",
      interval_seconds: 3600, owner_agent_id: 1, machine: "test-host",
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

  expect(active.querySelector(".agent-title-working")?.textContent).toBe("#25 · Build checks");
  expect(within(active).getByText("Working")).toBeTruthy();
  expect(within(active).getByText("Codex")).toBeTruthy();
  expect(active.querySelectorAll("svg")).toHaveLength(0);

  const shelled = screen.getByRole("link", { name: /#12 · Watch logs/ });
  expect(shelled.querySelector(".agent-title-working")).toBeNull();
  expect(within(shelled).getByText("Codex")).toBeTruthy();
  const shellsBadge = within(shelled).getByTitle("2 running shells");
  expect(shellsBadge.querySelector("svg.lucide-square-terminal")).toBeTruthy();
  expect(shellsBadge.querySelector("span[aria-hidden]")).toBeNull();
  expect(within(shellsBadge).queryByText("2")).toBeNull();
  expect(within(shellsBadge).getByText("2 running shells").classList.contains("sr-only")).toBe(true);

  const scheduled = screen.getByRole("link", { name: /#31 · Nightly sync/ });
  expect(scheduled.querySelector(".agent-title-working")).toBeNull();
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
  expect(getBackgroundTask).not.toHaveBeenCalled();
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
        owner_agent_id: 1,
        machine: "test-host",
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
        owner_agent_id: 1,
        machine: "test-host",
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
  expect(within(shellsRegion).getAllByRole("link")).toHaveLength(1);
  const harnessCmdTitle = within(shellsRegion).getByText("pnpm test --watch");
  expect(harnessCmdTitle.className).toContain("agent-title-working");
  expect(harnessCmdTitle.closest("a")).toBeNull();
  expect(harnessCmdTitle.closest("button")).toBeNull();
  expect(within(shellsRegion).getByText("Shell · Antigravity")).toBeTruthy();

  const workersRegion = screen.getByRole("region", { name: "Sub-Agents" });
  expect(within(workersRegion).getByText("3")).toBeTruthy();
  expect(within(workersRegion).getAllByRole("listitem")).toHaveLength(3);
  expect(within(workersRegion).getAllByRole("link").map((link) => link.getAttribute("href")))
    .toEqual(["/?agent_id=25"]);
  const harnessWorkerTitle = within(workersRegion).getByText("Codebase Researcher");
  expect(harnessWorkerTitle.className).toContain("agent-title-working");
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
