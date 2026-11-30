import { fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it } from "vitest";

import type { BackgroundTask } from "@/lib/contracts/types";

import { renderWithBrowser } from "@/test-support/render";

import { InspectorPanel } from "./inspector-panel";
import {
  cleanupInspectorTest,
  createInspectorQueryClient,
  getAgentInspectLive,
  getAgentShell,
  getBackgroundTask,
  liveFixture,
  QueryClientProvider,
  render,
  setupInspectorTest,
} from "./inspector-test-mock";

const shell: BackgroundTask = {
  task_id: "shell:5", kind: "shell", shell_session_id: 5, label: "Watch build", status: "running", inspectable: true,
};
const child: BackgroundTask = {
  task_id: "subagent:docs", kind: "subagent", label: "Index docs", harness: "codex",
  status: "completed", inspectable: true,
};

beforeEach(async () => {
  await setupInspectorTest();
  getAgentInspectLive.mockImplementation((agentId) => Promise.resolve(liveFixture({
    agent_id: agentId,
    background_work: { tasks: [shell, child], shells_available: true, subagents_state: "available" },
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
  const childTrigger = screen.getByRole("button", { name: /Index docs/ });
  expect(trigger.closest("ul")).toBe(childTrigger.closest("ul"));
  const monitor = screen.getByRole("link", { name: "Open shell monitor #5" });
  expect(monitor.getAttribute("href")).toBe("/shell/1/5");
  expect(monitor.closest("li")).toBe(trigger.closest("li"));
  expect(monitor.closest("button")).toBeNull();
  expect(childTrigger.closest("li")?.querySelector("a")).toBeNull();
  expect(getBackgroundTask).not.toHaveBeenCalled();
  expect(getAgentShell).not.toHaveBeenCalled();

  fireEvent.click(trigger);
  expect(await screen.findByText("Build ready")).toBeTruthy();
  expect(getBackgroundTask).toHaveBeenCalledWith(1, shell.task_id, undefined, expect.any(AbortSignal));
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
      subagents_state: "available",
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

it("requests the next child page on click and cancels it on an agent switch", async () => {
  let nextSignal: AbortSignal | undefined;
  getBackgroundTask.mockResolvedValueOnce({
    kind: "subagent", task: child, output: "First output page", next_cursor: "next",
  }).mockImplementation((_agent, _task, _cursor, signal) => {
    nextSignal = signal;
    return new Promise(() => undefined);
  });
  const queryClient = createInspectorQueryClient();
  const view = renderWithBrowser(
    <QueryClientProvider client={queryClient}><InspectorPanel agentId={1} /></QueryClientProvider>,
  );
  fireEvent.click(await screen.findByRole("button", { name: /Index docs/ }));
  expect(await screen.findByText("First output page")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Next page" }));
  await waitFor(() => expect(getBackgroundTask).toHaveBeenLastCalledWith(
    1, child.task_id, "next", expect.any(AbortSignal),
  ));

  view.rerender(
    <QueryClientProvider client={queryClient}><InspectorPanel agentId={2} /></QueryClientProvider>,
  );
  await waitFor(() => expect(nextSignal?.aborted).toBe(true));
  expect((await screen.findByRole("button", { name: /Index docs/ })).getAttribute("aria-expanded")).toBe("false");
  expect(screen.queryByText("First output page")).toBeNull();
  expect(getBackgroundTask).toHaveBeenCalledTimes(2);
  expect(getAgentShell).not.toHaveBeenCalled();
});

it("cancels an in-flight child detail when the row is closed", async () => {
  let detailSignal: AbortSignal | undefined;
  getBackgroundTask.mockImplementation((_agent, _task, _cursor, signal) => {
    detailSignal = signal;
    return new Promise(() => undefined);
  });
  render(<InspectorPanel agentId={1} />);
  const trigger = await screen.findByRole("button", { name: /Index docs/ });
  fireEvent.click(trigger);
  await waitFor(() => expect(detailSignal).toBeDefined());
  fireEvent.click(trigger);
  await waitFor(() => expect(detailSignal?.aborted).toBe(true));
  expect(screen.queryByText("Loading output…")).toBeNull();
  expect(getBackgroundTask).toHaveBeenCalledTimes(1);
});
