import { act, cleanup, fireEvent, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { LiveAgentTree, visibleAgentTree } from "@/components/agent-sidebar/live-tree";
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
  { harness: "external_mcp", status: "online", title: "External MCP", kind: "external", stop: false },
])("renders configuration from a $harness roster row beside a malformed row", ({ harness, status, title, kind, stop }) => {
  const row = {
    agent: "0190a000-0000-7000-8000-000000000010", alias: null, node: "mini",
    harness, status, kind, capabilities: { submit: true, stop },
  };
  const report = vi.fn();
  const { agents: [metadata] } = readLiveRosterResult({ agents: [{ ...row, alias: 42 }, row], unavailable_hosts: [] }, report);
  render(<WallClockProvider wallNow={() => 0}><CurrentInspector metadata={metadata} /></WallClockProvider>);
  expect(report).toHaveBeenCalledOnce();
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
  expect(within(subagentsRegion).getByText("Codebase Researcher").closest("a, button")).toBeNull();
  expect(within(subagentsRegion).getByText("Antigravity session")).toBeTruthy();
  expect(within(subagentsRegion).getByText("Explore repo").closest("a, button")).toBeNull();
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
      last_seen_at: "2026-12-16T00:04:00Z",
      chat_view: { hidden: true, unread: true, seen_seq: "0", manual_unread_revision: null },
    }] }}>
      <CurrentInspector metadata={{ node: "mini", harness: "codex", subagents: [
        { ...worker, agent },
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
    "Active 1m ago", "2 active schedules", "Unread update from the agent"]) {
    expect(card.getByText(text)).toBeTruthy();
  }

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
  const agents: readonly LiveConversationLink[] = [
    { agent: root, alias: "10" },
    { agent: hidden, alias: "20", parent: { agent: root },
      chat_view: { hidden: true, unread: false, seen_seq: "0", manual_unread_revision: null } },
    { agent: child, alias: "30", parent: { agent: hidden } },
    { agent: grandchild, alias: "40", parent: { agent: child } },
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
  const inspector = within(screen.getByRole("region", { name: "Sub-Agents" }));
  for (const view of [sidebar, inspector]) {
    expect(view.queryByText("#20")).toBeNull();
    const branch = view.getByRole("button", { name: "#30" }).closest("li")!;
    expect(within(branch).getByRole("button", { name: "#40" })).toBeTruthy();
  }
  fireEvent.click(inspector.getByRole("button", { name: "#40" }));
  expect(useStore.getState().activeId).toBe(grandchild);
});
