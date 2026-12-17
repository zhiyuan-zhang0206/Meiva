import { render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { describe, expect, it } from "vitest";

import type { AgentStepsSnapshot, StepItem } from "@/lib/contracts/types";
import { AgentStepsCard } from "./agent-steps";

const messages = { toUser: { stepsLabel: "Progress steps", stepsBlockedPrefix: "Waiting:" } };

function makeStep(index: number, status: StepItem["status"] = "pending", blocked_reason: string | null = null): StepItem {
  return {
    title: `Step ${index}`,
    status,
    blocked_reason,
    status_changed_at: "2026-12-15T09:00:00Z",
  };
}

function renderCard(snapshot: AgentStepsSnapshot | undefined) {
  return render(
    <NextIntlClientProvider locale="en" messages={messages}>
      <AgentStepsCard snapshot={snapshot} maxWidthCss="768px" />
    </NextIntlClientProvider>,
  );
}

describe("AgentStepsCard", () => {
  it("renders nothing when snapshot is missing or empty", () => {
    const { container, rerender } = renderCard(undefined);
    expect(container.firstChild).toBeNull();
    rerender(
      <NextIntlClientProvider locale="en" messages={messages}>
        <AgentStepsCard snapshot={{ steps: [], updated_at: null, max_visible_items: 6 }} />
      </NextIntlClientProvider>,
    );
    expect(container.firstChild).toBeNull();
  });

  it("stays expanded for active, blocked, and all-done lists without scrolling up to max_visible_items", () => {
    renderCard({
      steps: [
        makeStep(1, "done"),
        makeStep(2, "in_progress"),
        makeStep(3, "blocked", "Waiting for CI"),
        makeStep(4, "pending"),
      ],
      updated_at: "2026-12-15T09:05:00Z",
      max_visible_items: 6,
    });
    expect(screen.getByTestId("agent-steps")).toBeTruthy();
    expect(screen.getByText("Step 1")).toBeTruthy();
    expect(screen.getByText("Step 2")).toBeTruthy();
    const rings = screen.getByTestId("agent-steps-list").querySelectorAll("[data-testid=working-ring]");
    expect(rings).toHaveLength(1);
    expect(rings[0].closest("li")?.getAttribute("data-step-status")).toBe("in_progress");
    expect(screen.getByText(/Waiting for CI/)).toBeTruthy();
    const list = screen.getByTestId("agent-steps-list");
    expect(list.getAttribute("data-scrollable")).toBe("false");
    expect(list.style.maxHeight).toBe("");
  });

  it("enables internal scrolling when steps exceed max_visible_items", () => {
    renderCard({
      steps: Array.from({ length: 8 }, (_, i) => makeStep(i + 1, i === 6 ? "in_progress" : "done")),
      updated_at: "2026-12-15T09:05:00Z",
      max_visible_items: 6,
    });
    const list = screen.getByTestId("agent-steps-list");
    expect(list.getAttribute("data-scrollable")).toBe("true");
    expect(list.style.maxHeight).toBe("12rem");
  });
});
