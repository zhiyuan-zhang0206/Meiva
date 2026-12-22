import { act, cleanup, fireEvent, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { LiveAgentTree } from "@/components/agent-sidebar/live-tree";
import { visibleAgentTree } from "@/lib/agents/live-tree";
import type { LiveConversationLink } from "@/lib/contracts/types";
import { readLiveRosterResult } from "@/lib/transport/host/live-wire";
import { useStore } from "@/lib/state/store";
import { LiveChatViewProvider, WallClockProvider } from "@/lib/transport/transport-context";
import { renderWithProviders as render } from "@/test-support/render";

import { CurrentInspector } from "./inspector-panel";

afterEach(() => {
  cleanup();
  useStore.getState().setActiveId(null);
  useStore.getState().setShowHiddenLiveAgents(false);
  vi.useRealTimers();
});

it.each([
  { harness: "codex", status: "idling", title: "Codex", kind: "cluster", stop: true },
  { harness: "external_mcp", status: "idling", title: "External MCP", kind: "external", stop: false },
])("renders configuration from a $harness roster row", ({ harness, status, title, kind, stop }) => {
  const row = {
    agent: "0190a000-0000-7000-8000-000000000010", alias: null, node: "mini",
    harness, status, kind, capabilities: { submit: true, stop },
  };
  const { agents: [metadata] } = readLiveRosterResult({ agents: [row], unavailable_hosts: [] });
  render(<WallClockProvider wallNow={() => 0}><CurrentInspector metadata={metadata} /></WallClockProvider>);
  const configuration = screen.getByText("Configuration").closest("section")!;
  expect(within(configuration).getByText("mini")).toBeTruthy();
  expect(within(configuration).getByText(title)).toBeTruthy();
});

it("focuses current Subagents and renders background activity on idling hidden agents", () => {
  const common = {
    source: "platform",
    harness: "codex", node: "mini", model: "worker-model", last_active_at: null,
    active_shells_count: 0, active_schedules_count: 0, active_workers_count: 0,
    status: "idling", display_to_user: false,
  } as const;
  const focused = vi.fn();
  const inspect = vi.fn();
  const { container } = render(<WallClockProvider wallNow={() => 0}><CurrentInspector
    focusSection="subagents"
    onSectionFocused={focused}
    onInspectSubagentActivity={inspect}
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
  const running = screen.getByRole("button", { name: "#9101 · Running checks Working" });
  expect(within(running.closest("li")!).getByTestId("working-slot")).toBeTruthy();
  fireEvent.click(running);
  expect(useStore.getState().activeId).toBe("0190a000-0000-7000-8000-000000000010");
  expect(running.getAttribute("aria-current")).toBe("true");
  expect(screen.queryByText(/Visible checks|Finished checks/)).toBeNull();
  expect(screen.getByText("#9102 · Background checks")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "1 running shell" }));
  expect(useStore.getState().activeId).toBe("0190a000-0000-7000-8000-000000000013");
  expect(inspect).toHaveBeenCalledWith("0190a000-0000-7000-8000-000000000013", "shells");
  expect(screen.getByTitle("1 active descendant")).toBeTruthy();
  const configuration = screen.getByText("Configuration").closest("section")!;
  expect(within(configuration).getByText("mini")).toBeTruthy();
  expect(within(configuration).getByText("Codex")).toBeTruthy();
  expect(screen.queryByText("Liveness")).toBeNull();
  expect(screen.queryByText("Created")).toBeNull();
});

it("renders harness-internal subagents and active shells in CurrentInspector", async () => {
  vi.useFakeTimers();
  const longCommand = "pnpm exec vitest run src/components/inspector/inspector-panel-chrome.test.tsx --reporter=verbose";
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
              status: "running", label: longCommand, started_at: "2026-12-16T00:03:00Z",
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
  const longShellLabel = within(shellsRegion).getByText(longCommand);
  expect(longShellLabel.className).toContain("truncate");
  expect(within(shellsRegion).getByText("Shell · Claude Code")).toBeTruthy();
  expect(within(shellsRegion).queryByText("Running")).toBeNull();
  expect(within(shellsRegion).queryAllByTestId("working-ring")).toHaveLength(0);
  expect(within(shellsRegion).queryAllByRole("button")).toHaveLength(0);
  expect(shellsRegion.querySelectorAll("li svg")).toHaveLength(0);

  fireEvent.mouseEnter(longShellLabel);
  await act(() => vi.advanceTimersByTimeAsync(400));
  const shellTooltip = within(screen.getByTestId("shell-hover-card"));
  expect(shellTooltip.getByText(longCommand)).toBeTruthy();
  expect(shellTooltip.getByText(/Claude Code session/)).toBeTruthy();
  fireEvent.mouseLeave(longShellLabel);
  expect(screen.queryByTestId("shell-hover-card")).toBeNull();

  const subagentsRegion = screen.getByRole("region", { name: "Descendants" });
  expect(within(subagentsRegion).getByText("2")).toBeTruthy();
  const antigravityRow = within(subagentsRegion).getByText("Codebase Researcher");
  expect(antigravityRow.closest("a, button")).toBeNull();
  expect(within(subagentsRegion).queryByText("Antigravity session")).toBeNull();
  expect(within(subagentsRegion).queryByText("Claude Code session")).toBeNull();
  expect(subagentsRegion.querySelectorAll("time")).toHaveLength(0);
  expect(within(subagentsRegion).getByText("Explore repo").closest("a, button")).toBeNull();
  expect(within(subagentsRegion).getByTitle("1 active descendant")).toBeTruthy();

  fireEvent.mouseEnter(antigravityRow);
  await act(() => vi.advanceTimersByTimeAsync(400));
  const descendantTooltip = within(screen.getByRole("tooltip"));
  expect(descendantTooltip.getByText("Codebase Researcher")).toBeTruthy();
  expect(descendantTooltip.getByText("Antigravity session")).toBeTruthy();
  expect(descendantTooltip.getByText("Working")).toBeTruthy();
  expect(descendantTooltip.getByText("Active 1m ago")).toBeTruthy();
  fireEvent.mouseLeave(antigravityRow);
  expect(screen.queryByRole("tooltip")).toBeNull();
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
  fireEvent.click(screen.getByRole("button", { name: "Unnamed worker Working" }));
  expect(useStore.getState().activeId).toBe(workerUuid);
});

it("opens the shared Inspector hover card with the sidebar delay and warm transition", async () => {
  vi.useFakeTimers();
  const agent = "0190a000-0000-7000-8000-000000000041";
  const other = "0190a000-0000-7000-8000-000000000042";
  const worker = {
    source: "platform", alias: "41", status: "running", harness: "codex", node: "mini",
    display_to_user: false, active_shells_count: 0, active_schedules_count: 2, active_workers_count: 0,
  } as const;
  render(
    <LiveChatViewProvider value={{ loading: false, agents: [{
      agent, alias: "41", label: "Index worker", llm_model: "worker-model", reasoning_effort: "high",
      chat_view: { hidden: true, unread: true, seen_seq: "0", manual_unread_revision: null, has_open_question: false },
    }] }}>
      <CurrentInspector metadata={{ node: "mini", harness: "codex", subagents: [
        { ...worker, agent, last_active_at: "2026-12-16T00:04:00Z" },
        { ...worker, agent: other, label: "Check worker", started_at: "2026-12-16T00:03:00Z" },
      ] }} />
    </LiveChatViewProvider>,
    { wallNow: () => Date.parse("2026-12-16T00:05:00Z") },
  );

  const first = screen.getByRole("button", { name: "#41 · Index worker Working" });
  const second = screen.getByRole("button", { name: "#41 · Check worker Working" });
  fireEvent.mouseEnter(first);
  await act(() => vi.advanceTimersByTimeAsync(399));
  expect(screen.queryByRole("tooltip")).toBeNull();
  await act(() => vi.advanceTimersByTimeAsync(1));
  const card = within(screen.getByRole("tooltip"));
  for (const text of ["#41 · Index worker", "Working", "Codex", "mini", "Worker Model", "High",
    "Active 1m ago", "2 active schedules", "Unread message"]) {
    expect(card.getByText(text)).toBeTruthy();
  }
  expect(card.queryByText("Model")).toBeNull();
  expect(card.queryByText("Effort")).toBeNull();

  fireEvent.mouseLeave(first);
  expect(screen.queryByRole("tooltip")).toBeNull();
  fireEvent.mouseEnter(second);
  expect(within(screen.getByRole("tooltip")).getByText("#41 · Check worker")).toBeTruthy();
  expect(within(screen.getByRole("tooltip")).getByText("2m ago").getAttribute("datetime"))
    .toBe("2026-12-16T00:03:00Z");
  fireEvent.click(second);
  expect(useStore.getState().activeId).toBe(other);
  expect(screen.queryByRole("tooltip")).toBeNull();
});

it("shows the same visible descendants and nesting as the sidebar", () => {
  const root = "0190a000-0000-7000-8000-000000000101";
  const hidden = "0190a000-0000-7000-8000-000000000102";
  const child = "0190a000-0000-7000-8000-000000000103";
  const grandchild = "0190a000-0000-7000-8000-000000000104";
  const idleChild = "0190a000-0000-7000-8000-000000000105";
  const agents: readonly LiveConversationLink[] = [
    { agent: root, alias: "10" },
    { agent: hidden, alias: "20", parent: { agent: root },
      chat_view: { hidden: true, unread: false, seen_seq: "0", manual_unread_revision: null, has_open_question: false } },
    { agent: child, alias: "30", parent: { agent: hidden }, active: true, working: false, liveness: "active" },
    { agent: grandchild, alias: "40", parent: { agent: child }, active: true, working: true, liveness: "working" },
    { agent: idleChild, alias: "50", parent: { agent: root }, active: false, working: false, liveness: "idle" },
  ];
  useStore.getState().setActiveId(10);
  render(
    <LiveChatViewProvider value={{ agents, loading: false }}>
      <ul aria-label="Sidebar roster">
        <LiveAgentTree rows={visibleAgentTree(agents, false).roots} active={10} onSelect={vi.fn()} />
      </ul>
      <CurrentInspector metadata={{ node: "mini", harness: "codex" }} />
    </LiveChatViewProvider>,
    { wallNow: () => 0 },
  );

  const sidebar = within(screen.getByRole("list", { name: "Sidebar roster" }));
  const inspector = within(screen.getByRole("region", { name: "Descendants" }));
  expect(sidebar.getByRole("button", { name: "#50" })).toBeTruthy();
  expect(inspector.queryByRole("button", { name: "#50" })).toBeNull();
  expect(inspector.getByText("1")).toBeTruthy();
  for (const view of [sidebar, inspector]) {
    expect(view.queryByText("#20")).toBeNull();
    const branch = view.getByRole("button", { name: "#30" }).closest("li")!;
    expect(within(branch).getByRole("button", { name: "#40 Working" })).toBeTruthy();
  }
  fireEvent.click(inspector.getByRole("button", { name: "#40 Working" }));
  expect(useStore.getState().activeId).toBe(grandchild);
});

it("shows Active in hover card without inline subtitle or WorkingRing on active-only ObservedSession and hides Descendants when all children are idle", async () => {
  vi.useFakeTimers();
  const root = "0190a000-0000-7000-8000-000000000201";
  const idleChild = "0190a000-0000-7000-8000-000000000202";
  useStore.getState().setActiveId(201);
  const { container, rerender } = render(
    <LiveChatViewProvider value={{
      loading: false,
      agents: [
        { agent: root, alias: "201" },
        { agent: idleChild, alias: "202", parent: { agent: root }, active: false, working: false, liveness: "idle" },
      ],
    }}>
      <CurrentInspector metadata={{ node: "mini", harness: "antigravity" }} />
    </LiveChatViewProvider>,
    { wallNow: () => Date.parse("2026-12-16T00:05:00Z") },
  );
  expect(screen.queryByRole("region", { name: "Descendants" })).toBeNull();

  rerender(
    <LiveChatViewProvider value={{
      loading: false,
      agents: [
        { agent: root, alias: "201" },
        { agent: idleChild, alias: "202", parent: { agent: root }, active: false, working: false, liveness: "idle" },
      ],
    }}>
      <CurrentInspector
        metadata={{
          node: "mini",
          harness: "antigravity",
          subagents: [{
            source: "harness",
            agent: null,
            external_id: "conv-waiting",
            alias: null,
            label: "Waiting Coordinator",
            status: "running",
            working: false,
            active: true,
            liveness: "active",
            has_live_schedule: true,
            has_live_background: true,
            active_descendants_count: 2,
            active_hidden_descendants_count: 2,
            harness: "antigravity",
            node: "mini",
            model: null,
            started_at: "2026-12-16T00:04:00Z",
            last_active_at: "2026-12-16T00:04:00Z",
            display_to_user: false,
            active_shells_count: 0,
            active_schedules_count: 0,
            active_workers_count: 2,
          }],
        }}
      />
    </LiveChatViewProvider>,
  );

  const descendants = within(screen.getByRole("region", { name: "Descendants" }));
  expect(descendants.getByText("1")).toBeTruthy();
  expect(descendants.queryByRole("button", { name: "#202" })).toBeNull();
  const coordinator = descendants.getByText("Waiting Coordinator");
  expect(descendants.queryByText(/Antigravity session/)).toBeNull();
  expect(descendants.queryByText("1m ago")).toBeNull();
  expect(descendants.getByTitle("Active background work")).toBeTruthy();
  expect(descendants.getByTitle("Active schedule")).toBeTruthy();
  expect(descendants.getByTitle("2 active descendants")).toBeTruthy();
  expect(container.querySelectorAll("[data-testid=working-ring]")).toHaveLength(0);

  fireEvent.mouseEnter(coordinator);
  await act(() => vi.advanceTimersByTimeAsync(400));
  const tooltip = within(screen.getByRole("tooltip"));
  expect(tooltip.getByText("Waiting Coordinator")).toBeTruthy();
  expect(tooltip.getByText("Active")).toBeTruthy();
  expect(tooltip.getByText("Antigravity session")).toBeTruthy();
  expect(tooltip.getByText("Active 1m ago")).toBeTruthy();
});
