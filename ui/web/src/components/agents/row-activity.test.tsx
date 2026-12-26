import { act, cleanup, fireEvent, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { LiveSchedule } from "@/lib/contracts/types";
import { renderWithProviders } from "@/test-support/render";

import { AgentHoverGroup, AgentRow, AgentRowName } from "./agent-row";
import { RowActivity } from "./row-activity";

const SCHEDULE: LiveSchedule = {
  id: 1,
  external_id: null,
  source: "platform",
  name: "Check the build",
  status: "scheduled",
  trigger_kind: "every",
  interval_seconds: 600,
  cron_expr: null,
  run_at: null,
  timezone: null,
  next_launch_at: null,
};

afterEach(() => { cleanup(); vi.useRealTimers(); });

describe("RowActivity", () => {
  it("renders nothing when all activity counts are empty", () => {
    const { container } = renderWithProviders(
      <RowActivity
        agent={{ active_shells_count: 0, active_descendants_count: 0, active_schedules_count: 0, has_live_background: false }}
        onInspect={vi.fn()}
      />,
    );
    expect(container.children).toHaveLength(0);
  });

  it("packs shown icons right without spacers when descendants are absent", () => {
    const { container } = renderWithProviders(
      <RowActivity
        agent={{ active_shells_count: 1, active_descendants_count: 0, active_schedules_count: 2 }}
        onInspect={vi.fn()}
      />,
    );
    const cells = Array.from(container.children);
    expect(cells).toHaveLength(2);
    expect(cells[0].tagName).toBe("BUTTON");
    expect(cells[0].getAttribute("aria-label")).toBe("1 running shell");
    expect(cells[1].tagName).toBe("BUTTON");
    expect(cells[1].getAttribute("aria-label")).toBe("2 active schedules");
    expect(screen.getAllByRole("button")).toHaveLength(2);
    expect(container.querySelectorAll('span[aria-hidden="true"]')).toHaveLength(0);
    expect(container.querySelectorAll(".sr-only")).toHaveLength(0);
  });

  it("renders a single shown icon without trailing or leading spacers", () => {
    const { container } = renderWithProviders(
      <RowActivity
        agent={{ active_shells_count: 0, active_descendants_count: 2, active_schedules_count: 0 }}
        onInspect={vi.fn()}
      />,
    );
    const cells = Array.from(container.children);
    expect(cells).toHaveLength(1);
    expect(cells[0].tagName).toBe("BUTTON");
    expect(cells[0].getAttribute("aria-label")).toBe("2 active descendants");
  });

  it("keeps all three shared slots in order [shells, descendants, schedules] beside an independent working slot", () => {
    const { container } = renderWithProviders(
      <AgentRow
        depth={0}
        working={false}
        activity={
          <RowActivity
            agent={{ active_shells_count: 1, active_descendants_count: 3, active_schedules_count: 2 }}
            onInspect={vi.fn()}
          />
        }
      >
        <AgentRowName>worker</AgentRowName>
      </AgentRow>,
    );
    const pill = container.querySelector(".agent-row-pill")!;
    const children = Array.from(pill.children);
    expect(children).toHaveLength(5);
    expect(children[1].getAttribute("aria-label")).toBe("1 running shell");
    expect(children[2].getAttribute("aria-label")).toBe("3 active descendants");
    expect(children[3].getAttribute("aria-label")).toBe("2 active schedules");
    expect(children[4].getAttribute("data-testid")).toBe("working-slot");
    expect(children[4].className).toContain("size-3");
    expect(children[4].className).toContain("shrink-0");
  });

  it("gives buttons and non-interactive spans the same desktop and coarse-pointer cell size", () => {
    const interactive = renderWithProviders(
      <RowActivity
        agent={{ active_shells_count: 1, active_descendants_count: 0, active_schedules_count: 1 }}
        schedules={[SCHEDULE]}
        onInspect={vi.fn()}
      />,
    );
    const passive = renderWithProviders(
      <RowActivity
        agent={{ active_shells_count: 1, active_descendants_count: 0, active_schedules_count: 1 }}
      />,
    );
    for (const el of [...Array.from(interactive.container.children), ...Array.from(passive.container.children)]) {
      expect(el.className).toContain("size-5");
      expect(el.className).toContain("pointer-coarse:size-6");
    }
  });
});

it("keeps a non-shell wait passive and still, even with a dock handler", () => {
  vi.useFakeTimers();
  const inspect = vi.fn();
  const { container } = renderWithProviders(
    <RowActivity agent={{ has_live_background: true, active_shells_count: 0 }} harness="antigravity" onInspect={inspect} />,
  );
  const wait = screen.getByTitle("Waiting for background activity");
  expect(wait.querySelector(".lucide-hourglass")).toBeTruthy();
  expect(container.querySelector(".lucide-square-terminal, .working-ring, .animate-spin, button")).toBeNull();
  fireEvent.click(wait);
  expect(inspect).not.toHaveBeenCalled();
  fireEvent.mouseEnter(wait);
  act(() => { vi.advanceTimersByTime(400); });
  expect(screen.getByRole("tooltip").textContent).toContain("Antigravity");
});

it("shares cold and warm previews across shell, descendant and schedule cells", () => {
  vi.useFakeTimers();
  const inspect = vi.fn();
  renderWithProviders(
    <AgentHoverGroup>
      <RowActivity
        agent={{ has_live_background: true, active_descendants_count: 1 }}
        shells={[{
          kind: "shell", task_id: "harness:check", label: "pnpm test", status: "running", source: "harness",
          harness: "codex", inspectable: false, started_at: "2026-12-21T11:58:00Z",
        }]}
        schedules={[{ ...SCHEDULE, status: "error", last_error: "Build failed" }]}
        getDescendants={() => [{
          key: "helper", label: "Review change", harness: "claude_code", working: false,
          shellsCount: 0, schedulesCount: 0, descendantsCount: 0, shells: [], schedules: [], children: [],
        }]}
        onInspect={inspect}
      />
    </AgentHoverGroup>,
    { wallNow: () => Date.parse("2026-12-21T12:00:00Z") },
  );
  const shell = screen.getByRole("button", { name: "1 running shell" });
  expect(shell.querySelector(".lucide-square-terminal")).toBeTruthy();
  fireEvent.mouseEnter(shell);
  act(() => { vi.advanceTimersByTime(399); });
  expect(screen.queryByRole("tooltip")).toBeNull();
  act(() => { vi.advanceTimersByTime(1); });
  const preview = within(screen.getByRole("tooltip"));
  for (const label of ["Background Shells", "pnpm test", "Codex", "2m"]) expect(preview.getByText(label)).toBeTruthy();
  fireEvent.mouseLeave(shell);
  act(() => { vi.advanceTimersByTime(299); });
  const bot = screen.getByRole("button", { name: "1 active descendant" });
  fireEvent.mouseEnter(bot);
  const descendants = within(screen.getByRole("tooltip"));
  expect(descendants.getByText("Review change")).toBeTruthy();
  expect(descendants.getByText("Claude Code")).toBeTruthy();
  fireEvent.mouseLeave(bot);
  const clock = screen.getByRole("button", { name: "1 active schedule" });
  expect(within(clock).getByTestId("schedule-status-dot").className).not.toContain("orange");
  fireEvent.mouseEnter(clock);
  const schedules = within(screen.getByRole("tooltip"));
  expect(schedules.getByText("Build failed")).toBeTruthy();
  expect(schedules.getByText("Host")).toBeTruthy();
  expect(schedules.queryByRole("button")).toBeNull();
  fireEvent.click(clock);
  expect(screen.queryByRole("tooltip")).toBeNull();
  expect(inspect).toHaveBeenCalledWith("schedules");
});
