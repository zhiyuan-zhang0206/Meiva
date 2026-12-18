import { act, fireEvent, render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { describe, expect, it, vi } from "vitest";

import type { AgentStepsSnapshot, StepItem } from "@/lib/contracts/types";
import { ScrollArea } from "@/components/ui/scroll-area";
import { AgentStepsCard } from "./agent-steps";

const messages = { toUser: { stepsLabel: "Progress steps" } };

function makeStep(index: number, status: StepItem["status"] = "pending", title = `Step ${index}`): StepItem {
  return {
    title,
    status,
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

  it("shows a waiting title with the neutral active styling and no scrolling", () => {
    renderCard({
      steps: [
        makeStep(1, "done"),
        makeStep(2, "in_progress", "Waiting for CI to finish"),
        makeStep(3, "skipped"),
        makeStep(4, "pending"),
      ],
      updated_at: "2026-12-15T09:05:00Z",
      max_visible_items: 6,
    });
    expect(screen.getByTestId("agent-steps")).toBeTruthy();
    expect(screen.getByText("Step 1")).toBeTruthy();
    const rings = screen.getByTestId("agent-steps-list").querySelectorAll("[data-testid=working-ring]");
    expect(rings).toHaveLength(1);
    expect(rings[0].closest("li")?.getAttribute("data-step-status")).toBe("in_progress");
    const waiting = screen.getByText("Waiting for CI to finish");
    expect(waiting.closest("li")?.textContent).toBe("Waiting for CI to finish");
    expect(waiting.classList.contains("text-foreground")).toBe(true);
    const list = screen.getByTestId("agent-steps-list");
    expect(list.getAttribute("data-scrollable")).toBe("false");
    expect(screen.queryByTestId("agent-steps-viewport")).toBeNull();
  });

  it("enables internal scrolling when steps exceed max_visible_items", async () => {
    renderCard({
      steps: Array.from({ length: 8 }, (_, i) => makeStep(i + 1, i === 6 ? "in_progress" : "done")),
      updated_at: "2026-12-15T09:05:00Z",
      max_visible_items: 6,
    });
    const list = screen.getByTestId("agent-steps-list");
    expect(list.getAttribute("data-scrollable")).toBe("true");
    const viewport = screen.getByTestId("agent-steps-viewport");
    const area = viewport.closest<HTMLElement>('[data-slot="scroll-area"]');
    expect(viewport.contains(list)).toBe(true);
    expect(area?.style.getPropertyValue("--agent-steps-max-height")).toBe("12rem");

    vi.useFakeTimers();
    try {
      const track = area?.querySelector('[data-slot="scroll-area-scrollbar"]');
      expect(track?.getAttribute("data-visible")).toBe("false");
      fireEvent.scroll(viewport);
      expect(track?.getAttribute("data-visible")).toBe("true");
      await act(() => vi.advanceTimersByTimeAsync(800));
      expect(track?.getAttribute("data-visible")).toBe("false");
    } finally {
      vi.useRealTimers();
    }
  });

  it("puts the collapse toggle in a full-width header above the list, visible while collapsed", () => {
    renderCard({ steps: [makeStep(1, "in_progress")], updated_at: null, max_visible_items: 6 });
    const toggle = screen.getByTestId("agent-steps-toggle");
    const list = screen.getByTestId("agent-steps-list");
    expect(Boolean(toggle.compareDocumentPosition(list) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true);
    expect(toggle.className).toContain("w-full");
    expect(toggle.textContent).toBe("Progress steps");

    fireEvent.click(toggle);
    expect(screen.getByTestId("agent-steps").contains(toggle)).toBe(true);
    expect(toggle.hasAttribute("hidden")).toBe(false);
    expect(toggle.closest("[hidden]")).toBeNull();
  });

  it("scrolls inside the shared ScrollArea with no scrollbar styling of its own", () => {
    render(
      <NextIntlClientProvider locale="en" messages={messages}>
        <ScrollArea data-testid="reference" viewportClassName="max-h-24"><div style={{ height: 500 }} /></ScrollArea>
        <AgentStepsCard
          snapshot={{ steps: Array.from({ length: 8 }, (_, i) => makeStep(i + 1)), updated_at: null, max_visible_items: 6 }}
        />
      </NextIntlClientProvider>,
    );
    const stepsArea = screen.getByTestId("agent-steps-viewport").closest<HTMLElement>('[data-slot="scroll-area"]')!;
    const reference = screen.getByTestId("reference");
    const track = (area: HTMLElement) => area.querySelector('[data-slot="scroll-area-scrollbar"]');
    expect(track(stepsArea)).not.toBeNull();
    // Same track classes as a bare ScrollArea (the one the timeline and sidebar use): no scrollbarClassName override.
    expect(track(stepsArea)!.className).toBe(track(reference)!.className);
    // The list never scrolls natively: a native bar is the thick bright one the shared component hides.
    const list = screen.getByTestId("agent-steps-list");
    expect(stepsArea.contains(list)).toBe(true);
    for (const el of [list, ...stepsArea.querySelectorAll("*")]) {
      if (el.matches('[data-slot="scroll-area-viewport"], [data-slot="scroll-area-scrollbar"], [data-slot="scroll-area-thumb"]')) continue;
      expect(el.className).not.toMatch(/\boverflow-(y-)?(auto|scroll)\b|\bscrollbar-|meiva-thin-scrollbar/);
    }
  });

  it("shows no tooltips: no title attribute, SVG title or tooltip element anywhere in the card, hover included", () => {
    renderCard({
      steps: [
        makeStep(1, "done"), makeStep(2, "done"), makeStep(3, "in_progress", "Waiting for CI to finish"),
        makeStep(4, "pending"), makeStep(5, "skipped"), makeStep(6), makeStep(7),
      ],
      updated_at: null,
      max_visible_items: 6,
    });
    const card = screen.getByTestId("agent-steps");
    const toggle = screen.getByTestId("agent-steps-toggle");
    const noTooltips = () => {
      expect(card.querySelectorAll("[title]")).toHaveLength(0);
      expect(card.querySelectorAll("svg title")).toHaveLength(0);
      expect(card.querySelectorAll('[role="tooltip"], [data-slot*="tooltip"], [data-radix-tooltip-content]')).toHaveLength(0);
      expect(document.querySelectorAll('[role="tooltip"], [data-slot*="tooltip"]')).toHaveLength(0);
    };
    noTooltips();
    for (const el of [toggle, screen.getByText("Step 1"), screen.getByText("Waiting for CI to finish"), ...card.querySelectorAll("svg")]) {
      fireEvent.pointerEnter(el);
      fireEvent.mouseOver(el);
      fireEvent.focus(el);
    }
    noTooltips();
    // The toggle stays named for assistive tech without a tooltip.
    expect(toggle.getAttribute("aria-label")).toBe("Progress steps");
  });

  it("can collapse and reopen without losing updates received while collapsed", () => {
    const snapshot = { steps: [makeStep(1)], updated_at: null, max_visible_items: 6 };
    const { rerender } = renderCard(snapshot);
    const toggle = screen.getByRole("button", { name: "Progress steps" });
    const panel = document.getElementById(toggle.getAttribute("aria-controls")!);
    expect(toggle.getAttribute("aria-expanded")).toBe("true");

    fireEvent.click(toggle);
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(panel?.hidden).toBe(true);
    rerender(
      <NextIntlClientProvider locale="en" messages={messages}>
        <AgentStepsCard snapshot={{ ...snapshot, steps: [makeStep(1, "done"), makeStep(2)] }} />
      </NextIntlClientProvider>,
    );
    expect(screen.queryByRole("list")).toBeNull();

    fireEvent.click(toggle);
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    expect(panel?.hidden).toBe(false);
    expect(screen.getByText("Step 1").closest("li")?.dataset.stepStatus).toBe("done");
    expect(screen.getByText("Step 2")).toBeTruthy();
  });

  it("draws the working ring on the in-progress row inside the scrollable viewport", () => {
    renderCard({
      steps: Array.from({ length: 8 }, (_, i) => makeStep(i + 1, i === 6 ? "in_progress" : "done")),
      updated_at: "2026-12-15T09:05:00Z",
      max_visible_items: 6,
    });
    const viewport = screen.getByTestId("agent-steps-viewport");
    const rings = screen.getAllByTestId("working-ring");
    expect(rings).toHaveLength(1);
    expect(viewport.contains(rings[0])).toBe(true);
    expect(rings[0].closest("li")?.dataset.stepStatus).toBe("in_progress");
  });
});
