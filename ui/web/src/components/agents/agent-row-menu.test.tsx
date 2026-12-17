import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { beforeEach, afterEach, beforeAll, describe, expect, it, vi } from "vitest";

import type { AgentRow as AgentRowType } from "@/lib/contracts/types";

import { AgentRow } from "./agent-row";
import { NonceProvider } from "@/lib/auth/nonce-context";
import { capabilitiesForHarness } from "@/test-support/harness-capabilities";
import { renderWithBrowser as rtlRender } from "@/test-support/render";
import { WallClockProvider } from "@/lib/transport/transport-context";
import { resetTransport, transport } from "@/test-support/fake-api";
beforeEach(() => {
  resetTransport();
  transport.getSystemStatus.mockRejectedValue(new Error("no network in tests"));
  transport.getSettings.mockRejectedValue(new Error("no network in tests"));
  transport.putSetting.mockRejectedValue(new Error("no network in tests"));
});


afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

beforeAll(() => {
  Element.prototype.hasPointerCapture = () => false;
  Element.prototype.setPointerCapture = () => undefined;
  Element.prototype.releasePointerCapture = () => undefined;
  Element.prototype.scrollIntoView = () => undefined;
});

function render(ui: React.ReactElement, settings: Record<string, unknown> = {}) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  qc.setQueryData(["user-settings"], settings);
  return rtlRender(
    <WallClockProvider wallNow={() => Date.now()}>
      <QueryClientProvider client={qc}>{ui}</QueryClientProvider>
    </WallClockProvider>,
  );
}

function ag(agent_id: number, overrides: Partial<AgentRowType> = {}): AgentRowType {
  const harness = overrides.harness ?? "meiva";
  return {
    agent_id,
    spawner: "user",
    harness,
    capabilities: capabilitiesForHarness(harness),
    fork_source_agent_id: null,
    status: "running",
    spawned_at: "2026-05-07T00:00:00.000000Z",
    last_active_at: "2026-05-07T00:00:00.000000Z", last_inbound_at: "2026-05-07T00:00:00.000000Z",
    label: null,
    machine: "test-machine",
    supports_vision: true,
    llm_model: null, reasoning_effort: null,
    liveness_state: "online",
    has_pending_question: false,
    has_unread_user_messages: false,
    ...overrides,
  };
}

const noop = () => undefined;
const baseProps = {
  label: undefined,
  active: false,
  pending: undefined,
  onSelect: noop,
  onRestart: noop,
  onFork: noop,
  onRename: noop,
  onCompact: noop,
};

it("keeps time off the row even when an older client saved a time display mode", () => {
  const { getByRole } = render(
    <AgentRow {...baseProps} agent={ag(1, { status: "idling" })} label="Draft review" depth={0} ancestorsIsLast={[]} />,
    { "display.time_mode": "spawned" },
  );
  expect(getByRole("button", { name: "#1 · Draft review" }).textContent).toBe("#1 · Draft review");
});

it("renders activity icons in shells → subagents → schedules order in equal cells, badges the count only on subagents, and opens the matching section", () => {
  const inspect = vi.fn();
  render(
    <AgentRow
      {...baseProps}
      agent={ag(1, { active_schedules_count: 10, active_shells_count: 2, active_workers_count: 12 })}
      depth={0}
      ancestorsIsLast={[]}
      onInspect={inspect}
    />,
  );

  const shells = screen.getByRole("button", { name: "2 running shells" });
  const workers = screen.getByRole("button", { name: "12 active sub-agents" });
  const schedule = screen.getByRole("button", { name: "10 active schedules" });
  expect(shells.getAttribute("title")).toBe("2 running shells");
  expect(workers.getAttribute("title")).toBe("12 active sub-agents");
  expect(schedule.getAttribute("title")).toBe("10 active schedules");
  expect(shells.querySelector("svg.lucide-square-terminal")).toBeTruthy();
  expect(workers.querySelector("svg.lucide-bot")).toBeTruthy();
  expect(schedule.querySelector("svg.lucide-clock")).toBeTruthy();

  expect(workers.querySelector("[data-testid=activity-count]")?.textContent).toBe("12");
  for (const iconOnly of [shells, schedule]) {
    expect(iconOnly.textContent).toBe("");
    expect(iconOnly.querySelector("[data-testid=activity-count]")).toBeNull();
  }
  // Every cell has the same box, so a count never shifts its icon off the shared column.
  for (const cell of [shells, workers, schedule]) {
    expect(cell.classList.contains("size-5")).toBe(true);
    expect(cell.querySelector("[style]")).toBeNull();
  }

  expect(shells.compareDocumentPosition(workers) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(workers.compareDocumentPosition(schedule) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  fireEvent.click(shells);
  fireEvent.click(workers);
  fireEvent.click(schedule);
  expect(inspect.mock.calls).toEqual([["shells"], ["subagents"], ["schedules"]]);
});

it("badges a single sub-agent and keeps the working ring in the reserved right-edge slot", () => {
  const props = { ...baseProps, depth: 0, ancestorsIsLast: [], onInspect: vi.fn() };
  const counts = { active_schedules_count: 1, active_workers_count: 1, has_unread_user_messages: true };
  const { container, rerender } = render(<AgentRow {...props} agent={ag(1, { status: "running", ...counts })} />);
  const workers = screen.getByRole("button", { name: /sub-agent/ });
  expect(workers.querySelector("[data-testid=activity-count]")?.textContent).toBe("1");
  const slot = container.querySelector<HTMLElement>("[data-testid=working-slot]")!;
  expect(slot.querySelector("[data-testid=working-ring]")).not.toBeNull();
  const schedule = screen.getByRole("button", { name: /schedule/ });
  expect(schedule.compareDocumentPosition(slot) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(schedule.parentElement?.querySelector("[data-testid=working-ring]")).toBeNull();
  // The slot is the pill's last flow child; only the absolutely placed attention bar follows it.
  const bar = screen.getByTestId("attention-bar");
  expect(slot.nextElementSibling).toBe(bar);

  // Stopping work empties the slot but keeps it, so neither the icons nor the bar move.
  rerender(<AgentRow {...props} agent={ag(1, { status: "idling", ...counts })} />);
  const idleSlot = container.querySelector<HTMLElement>("[data-testid=working-slot]")!;
  expect(idleSlot.classList.contains("size-3")).toBe(true);
  expect(idleSlot.childElementCount).toBe(0);
});

describe("AgentRow response indicators", () => {
  it("renders the flush right-edge orange bar on the row item when unread", () => {
    const { getByRole } = render(
      <AgentRow {...baseProps} agent={ag(1, { has_unread_user_messages: true })} depth={0} ancestorsIsLast={[]} />,
    );
    const indicator = getByRole("img", { name: "Unread update from the agent" });
    expect(indicator.parentElement?.lastElementChild).toBe(indicator);
    expect(indicator.className).toContain("rounded-full");
    expect(indicator.className).toContain("bg-meiva-sunset-orange");
    expect(indicator.className).toContain("w-[2.5px]");
  });

  it("uses question semantics ahead of unread on the trailing attention indicator and keeps the working ring", () => {
    const { container, getByRole, queryByRole } = render(
      <AgentRow
        {...baseProps}
        agent={ag(1, { status: "running", has_unread_user_messages: true, has_pending_question: true })}
        label="A long agent title that has to truncate before the response icon"
        pending="compacting"
        depth={0}
        ancestorsIsLast={[]}
      />,
    );
    const indicator = getByRole("img", { name: "Question awaiting an answer" });
    expect(indicator.parentElement?.lastElementChild).toBe(indicator);
    expect(indicator.parentElement).toBe(container.querySelector(".agent-row-pill"));
    expect(indicator.className).toContain("bg-meiva-sunset-orange");
    expect(indicator.querySelector("svg")).toBeNull();
    expect(queryByRole("img", { name: "Unread update from the agent" })).toBeNull();
    expect(container.querySelector(".agent-row-pill [data-testid=working-ring]")).toBeTruthy();
    expect(container.querySelector(".agent-row-pill .animate-spin")).toBeTruthy();
  });
});

describe("AgentRow right-click context menu", () => {
  function openMenu(row: HTMLElement) {
    fireEvent.contextMenu(row);
  }

  it("nonces the Radix scroll-lock stylesheet when the menu opens", async () => {
    const { container } = render(
      <NonceProvider value="response-nonce">
        <AgentRow {...baseProps} agent={ag(1)} depth={0} ancestorsIsLast={[]} />
      </NonceProvider>,
    );
    openMenu(container.querySelector("li")!);
    expect(await screen.findByRole("menu")).toBeTruthy();

    await waitFor(() => {
      const scrollLock = Array.from(document.head.querySelectorAll("style"))
        .find((style) => style.textContent.includes("data-scroll-locked"));
      expect(scrollLock?.getAttribute("nonce")).toBe("response-nonce");
    });
  });

  it.each(["meiva", "claude_code", "codex", "antigravity"] as const)(
    "drives Compact, Restart, and Fork menu items from agent.capabilities (%s)",
    (harness) => {
      const capabilities = capabilitiesForHarness(harness);
      const { container } = render(
        <AgentRow {...baseProps} agent={ag(1, { harness, capabilities })} depth={0} ancestorsIsLast={[]} />,
      );
      openMenu(container.querySelector("li")!);
      expect(screen.queryByText("Compact") !== null).toBe(capabilities.can_compact);
      expect(screen.queryByText("Restart") !== null).toBe(capabilities.can_restart_while_running);
      expect(screen.queryByText("Fork") !== null).toBe(capabilities.can_fork);
      expect(screen.queryByText("Fork with prompt…") !== null).toBe(capabilities.can_fork);
    },
  );

  it("keeps Restart available for an idle external harness", () => {
    const idle = render(
      <AgentRow {...baseProps} agent={ag(1, { harness: "codex", status: "idling" })} depth={0} ancestorsIsLast={[]} />,
    );
    openMenu(idle.container.querySelector("li")!);
    expect(screen.getByText("Restart")).toBeTruthy();
  });

  it.each(["running", "idling"] as const)(
    "offers native lifecycle and fork actions for a %s row",
    (status) => {
      const { container } = render(
        <AgentRow {...baseProps} agent={ag(2, { status })} depth={0} ancestorsIsLast={[]} />,
      );
      openMenu(container.querySelector("li")!);
      expect(screen.getAllByRole("menuitem").map((item) => item.textContent.trim())).toEqual([
        "Rename", "Restart", "Compact", "Fork", "Fork with prompt…",
      ]);
    },
  );

  it.each([
    ["meiva", ["Rename", "Restart", "Compact", "Fork", "Fork with prompt…"]],
    ["claude_code", ["Rename", "Restart", "Fork", "Fork with prompt…"]],
    ["codex", ["Rename", "Restart", "Fork", "Fork with prompt…"]],
    ["antigravity", ["Rename", "Restart"]],
  ] as const)(
    "offers only supported actions for a hidden %s row",
    (harness, expected) => {
      const { container } = render(
        <AgentRow {...baseProps} agent={ag(2, { harness, status: "idling", display_to_user: false })} depth={0} ancestorsIsLast={[]} />,
      );
      openMenu(container.querySelector("li")!);
      expect(screen.getAllByRole("menuitem").map((item) => item.textContent.trim())).toEqual(expected);
    },
  );

  it("quick Fork calls onFork with no prompt (undefined)", () => {
    const onFork = vi.fn();
    const { container } = render(
      <AgentRow
        {...baseProps}
        onFork={onFork}
        agent={ag(1)}
        depth={0}
        ancestorsIsLast={[]}
      />,
    );
    openMenu(container.querySelector("li")!);
    fireEvent.click(screen.getByText("Fork"));
    expect(onFork).toHaveBeenCalledOnce();
    expect(onFork).toHaveBeenCalledWith();
  });

  it("Rename menu item opens the inline rename input without closing on menu teardown, so touch long-press can rename", () => {
    const onRename = vi.fn();
    const { container } = render(
      <AgentRow
        {...baseProps}
        label="old-name"
        onRename={onRename}
        agent={ag(9)}
        depth={0}
        ancestorsIsLast={[]}
      />,
    );
    openMenu(container.querySelector("li")!);
    fireEvent.click(screen.getByText("Rename"));
    const input = screen.getByLabelText<HTMLInputElement>("Rename agent 9");
    expect(input.value).toBe("old-name");
    fireEvent.change(input, { target: { value: "touch-renamed" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(onRename).toHaveBeenCalledExactlyOnceWith("touch-renamed");
  });
});
