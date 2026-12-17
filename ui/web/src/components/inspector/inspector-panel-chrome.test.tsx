import { cleanup, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { WallClockProvider } from "@/lib/transport/transport-context";
import { renderWithProviders as render } from "@/test-support/render";

import { CurrentInspector } from "./inspector-panel";

afterEach(cleanup);

it("focuses current Subagents and renders background activity on idling hidden agents", () => {
  const common = {
    source: "platform",
    harness: "codex", node: "mini", model: "worker-model", last_active_at: null,
    active_shells_count: 0, active_schedules_count: 0, active_workers_count: 0,
    status: "idling", display_to_user: false,
  } as const;
  const focused = vi.fn();
  const { container } = render(<WallClockProvider wallNow={() => 0}><CurrentInspector
    focusSection="subagents"
    onSectionFocused={focused}
    metadata={{ node: "mini", harness: "codex", subagents: [
      { ...common, agent: "0190a000-0000-7000-8000-000000000010", alias: "9101", status: "running", label: "Running checks" },
      { ...common, agent: "0190a000-0000-7000-8000-000000000011", alias: "9122", status: "running", label: "Visible checks", display_to_user: true },
      { ...common, agent: "0190a000-0000-7000-8000-000000000012", alias: "9123", label: "Finished checks" },
      { ...common, agent: "0190a000-0000-7000-8000-000000000013", alias: "9102", label: "Background checks",
        active_shells_count: 1, active_schedules_count: 1, active_workers_count: 1 },
    ] }}
  /></WallClockProvider>);
  const section = container.querySelector('[data-inspector-section="subagents"]');
  expect(section).toBe(document.activeElement);
  expect(focused).toHaveBeenCalledOnce();
  const runningLink = screen.getByText("#9694 · Running checks").closest("a");
  expect(runningLink?.getAttribute("href")).toBe("/?agent_id=9694");
  expect(screen.queryByText(/Visible checks|Finished checks/)).toBeNull();
  expect(screen.getByText("#9102 · Background checks")).toBeTruthy();
  expect(screen.getByTitle("1 running shell")).toBeTruthy();
  expect(screen.getByTitle("1 active schedule")).toBeTruthy();
  expect(screen.getByTitle("1 active sub-agent")).toBeTruthy();
  const configuration = screen.getByText("Configuration").closest("section")!;
  expect(within(configuration).getByText("mini")).toBeTruthy();
  expect(within(configuration).getByText("Codex")).toBeTruthy();
  expect(screen.queryByText("Liveness")).toBeNull();
  expect(screen.queryByText("Created")).toBeNull();
});

it("renders harness-internal subagents and active shells in CurrentInspector", () => {
  render(
    <WallClockProvider wallNow={() => Date.parse("2026-12-16T00:05:00Z")}>
      <CurrentInspector
        metadata={{
          node: "mini",
          harness: "antigravity",
          shells: [
            {
              task_id: "shell:0", kind: "shell", source: "platform", harness: null,
              status: "running", label: "dev-box", started_at: "2026-12-16T00:00:00Z",
              inspectable: false, uptime_seconds: null, shell_session_id: 0, expires_at: null,
            },
            {
              task_id: "harness:task-1", kind: "shell", source: "harness", harness: "claude_code",
              status: "running", label: "pnpm test --watch", started_at: "2026-12-16T00:03:00Z",
              inspectable: false, uptime_seconds: null, shell_session_id: null, expires_at: null,
            },
          ],
          subagents: [
            {
              source: "harness", agent: null, external_id: "conv-abc", alias: null,
              label: "Codebase Researcher", status: "running", harness: "antigravity", node: "mini",
              model: null, started_at: "2026-12-16T00:04:00Z", last_active_at: "2026-12-16T00:04:00Z",
              display_to_user: false, active_shells_count: 0, active_schedules_count: 0, active_workers_count: 1,
            },
            {
              source: "harness", agent: null, external_id: "task-2", alias: null,
              label: "Explore repo", status: "running", harness: "claude_code", node: "mini",
              model: null, started_at: "2026-12-16T00:04:30Z", last_active_at: "2026-12-16T00:04:30Z",
              display_to_user: false, active_shells_count: 0, active_schedules_count: 0, active_workers_count: 0,
            },
          ],
        }}
      />
    </WallClockProvider>,
  );

  const shellsRegion = screen.getByRole("region", { name: "Background Shells" });
  expect(within(shellsRegion).getByText("2")).toBeTruthy();
  expect(within(shellsRegion).getByText("dev-box")).toBeTruthy();
  expect(within(shellsRegion).getByText("Shell · #0")).toBeTruthy();
  expect(within(shellsRegion).getByText("pnpm test --watch")).toBeTruthy();
  expect(within(shellsRegion).getByText("Shell · Claude Code")).toBeTruthy();
  expect(within(shellsRegion).queryAllByRole("button")).toHaveLength(0);

  const subagentsRegion = screen.getByRole("region", { name: "Sub-Agents" });
  expect(within(subagentsRegion).getByText("2")).toBeTruthy();
  expect(within(subagentsRegion).getByText("Codebase Researcher").closest("a")).toBeNull();
  expect(within(subagentsRegion).getByText("Antigravity session")).toBeTruthy();
  expect(within(subagentsRegion).getByText("Explore repo").closest("a")).toBeNull();
  expect(within(subagentsRegion).getByText("Claude Code session")).toBeTruthy();
  expect(within(subagentsRegion).getByTitle("1 active sub-agent")).toBeTruthy();
});

it("navigates to live platform subagent UUID when alias is absent", () => {
  const workerUuid = "0190a000-0000-7000-8000-000000000099";
  render(
    <WallClockProvider wallNow={() => 0}>
      <CurrentInspector
        metadata={{
          node: "mini",
          harness: "codex",
          subagents: [{
            source: "platform",
            agent: workerUuid,
            external_id: null,
            alias: null,
            label: "Unnamed worker",
            status: "running",
            harness: "codex",
            node: "mini",
            model: "worker-model",
            started_at: null,
            last_active_at: null,
            display_to_user: false,
            active_shells_count: 0,
            active_schedules_count: 0,
            active_workers_count: 0,
          }],
        }}
      />
    </WallClockProvider>,
  );
  const link = screen.getByText("Unnamed worker").closest("a");
  expect(link?.getAttribute("href")).toBe(`/?agent_id=${workerUuid}`);
});
