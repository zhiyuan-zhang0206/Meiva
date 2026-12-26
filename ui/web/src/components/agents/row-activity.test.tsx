import { act, cleanup, fireEvent, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { renderWithProviders } from "@/test-support/render";

import { AgentRow, AgentRowName } from "./agent-row";
import { RowActivity } from "./row-activity";

afterEach(() => { cleanup(); vi.useRealTimers(); });

describe("RowActivity", () => {
  it("renders nothing when all activity counts are empty", () => {
    const { container } = renderWithProviders(
      <RowActivity
        agent={{ active_shells_count: 0, active_descendants_count: 0, active_schedules_count: 0 }}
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
        onInspect={vi.fn()}
      />,
    );
    const passive = renderWithProviders(
      <RowActivity
        agent={{ active_shells_count: 1, active_descendants_count: 0, active_schedules_count: 1 }}
      />,
    );
    for (const el of [...Array.from(interactive.container.children), ...Array.from(passive.container.children)]) {
      expect(el.hasAttribute("title")).toBe(false);
      expect(el.className).toContain("size-5");
      expect(el.className).toContain("pointer-coarse:size-6");
    }
  });

  it("offers only the three dock actions, without tooltips or schedule badges", () => {
    vi.useFakeTimers();
    const inspect = vi.fn();
    renderWithProviders(
      <RowActivity
        agent={{ active_shells_count: 1, active_descendants_count: 2, active_schedules_count: 1 }}
        onInspect={inspect}
      />,
    );
    const buttons = screen.getAllByRole("button");
    expect(buttons).toHaveLength(3);
    expect(screen.queryByTestId("schedule-status-dot")).toBeNull();
    for (const button of buttons) {
      fireEvent.mouseEnter(button);
      act(() => { vi.advanceTimersByTime(1_000); });
      expect(screen.queryByRole("tooltip")).toBeNull();
      fireEvent.mouseLeave(button);
      fireEvent.click(button);
    }
    expect(inspect.mock.calls).toEqual([["shells"], ["descendants"], ["schedules"]]);
  });
});
