// The Host's own rows of a harness switch, read and drawn as the page does it.

import { fireEvent, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";

import { TimelineView } from "@/components/timeline";
import { cleanupTimelineTest, render } from "@/components/timeline/view/timeline-test-mock";
import { readTimelinePageV4 } from "@/lib/transport/host/live-wire";

import pages from "../../../../../../base/api_contracts/tests/fixtures/harness_handoff_pages.json";
import { createTimelineState } from "./timeline";
import { toBackendTimelineItem } from "./timeline-view-model";

const AGENT = "0190a000-0000-7000-8000-000000000001";

afterEach(cleanupTimelineTest);

function openCard(page: unknown, title = "Harness switch · Claude Code → Codex"): HTMLElement {
  const rows = createTimelineState(readTimelinePageV4(page).items);
  const items = [...rows.values()].map((row) => toBackendTimelineItem(row, AGENT));
  const { container } = render(<TimelineView items={items} />);
  const run = screen.queryByTestId("turn-toggle");
  if (run?.getAttribute("aria-expanded") === "false") fireEvent.click(run);
  const header = screen.getByRole("button", { name: title });
  expect(header.getAttribute("aria-expanded")).toBe("false");
  expect(container.textContent).not.toContain("switched");
  fireEvent.click(header);
  return container;
}

it("shows why the harness switched, then the whole letter as Markdown", () => {
  const card = openCard(pages.letter);
  const text = card.textContent;
  const reason = "Harness switched from Claude Code to Codex because the Agent requested a switch at turn end.";
  expect(text.indexOf(reason)).toBeGreaterThan(-1);
  expect(text.indexOf("Where things stand")).toBeGreaterThan(text.indexOf(reason));
  expect(screen.getByRole("heading", { name: "Where things stand" })).toBeTruthy();
  expect(screen.getAllByRole("listitem")).toHaveLength(2);
  expect(text).toContain("Harness switched from here to there because this line is part of the letter.");
  expect(text).not.toContain("system_note");
});

it("shows only the reason when nobody left a letter", () => {
  const card = openCard(pages.no_letter);
  expect(card.textContent).toContain(
    "Harness switched from Claude Code to Codex because the user requested a runtime change.",
  );
  expect(screen.queryByRole("heading")).toBeNull();
});

it("shows the model change and letter on the same harness", () => {
  const card = openCard(pages.same_harness, "Runtime switch · Claude Code");
  expect(card.textContent).toContain(
    "Runtime switched on Claude Code from provider default (effort default) to first (effort default).",
  );
  expect(screen.getByRole("heading", { name: "Where things stand" })).toBeTruthy();
  expect(card.textContent).not.toContain("Recent human-visible exchanges");
});
