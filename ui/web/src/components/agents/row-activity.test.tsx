import { cleanup, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { LiveSchedule } from "@/lib/contracts/types";
import { renderWithProviders } from "@/test-support/render";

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

afterEach(cleanup);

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

  it("keeps a spacer in the middle column when shells and schedules are shown without descendants", () => {
    const { container } = renderWithProviders(
      <RowActivity
        agent={{ active_shells_count: 1, active_descendants_count: 0, active_schedules_count: 2 }}
        onInspect={vi.fn()}
      />,
    );
    const cells = Array.from(container.children);
    expect(cells).toHaveLength(3);
    expect(cells[0].tagName).toBe("BUTTON");
    expect(cells[0].getAttribute("aria-label")).toBe("1 running shell");
    expect(cells[1].tagName).toBe("SPAN");
    expect(cells[1].getAttribute("aria-hidden")).toBe("true");
    expect(cells[1].textContent).toBe("");
    expect(cells[2].tagName).toBe("BUTTON");
    expect(cells[2].getAttribute("aria-label")).toBe("2 active schedules");
    expect(screen.getAllByRole("button")).toHaveLength(2);
    expect(container.querySelectorAll(".sr-only")).toHaveLength(0);
  });

  it("keeps a trailing spacer after descendants without reserving the leading shells column", () => {
    const { container } = renderWithProviders(
      <RowActivity
        agent={{ active_shells_count: 0, active_descendants_count: 2, active_schedules_count: 0 }}
        onInspect={vi.fn()}
      />,
    );
    const cells = Array.from(container.children);
    expect(cells).toHaveLength(2);
    expect(cells[0].tagName).toBe("BUTTON");
    expect(cells[0].getAttribute("aria-label")).toBe("2 active descendants");
    expect(cells[1].tagName).toBe("SPAN");
    expect(cells[1].getAttribute("aria-hidden")).toBe("true");
    expect(cells[1].textContent).toBe("");
  });

  it("gives buttons, non-interactive spans, and spacers the same coarse-pointer cell size", () => {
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
