import { cleanup, fireEvent, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { LiveAgentTree } from "@/components/agent-sidebar/live-tree";
import { visibleAgentTree } from "@/lib/agents/live-tree";
import type { LiveConversationLink } from "@/lib/contracts/types";
import { useStore } from "@/lib/state/store";
import { LiveChatViewProvider, WallClockProvider } from "@/lib/transport/transport-context";
import { renderWithProviders as render } from "@/test-support/render";

import { CurrentInspector } from "./inspector-panel";

afterEach(() => {
  cleanup();
  useStore.getState().setActiveId(null);
  vi.useRealTimers();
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
        <LiveAgentTree rows={visibleAgentTree(agents).roots} active={10} onSelect={vi.fn()} />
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
