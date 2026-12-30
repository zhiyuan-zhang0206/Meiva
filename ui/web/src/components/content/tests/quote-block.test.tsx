import { act, fireEvent, screen, within } from "@testing-library/react";
import { expect, it, vi } from "vitest";

import { QuoteBlock } from "@/components/content/quote-block";
import { fakeBrowser } from "@/lib/browser/testing";
import type { ChatQuote } from "@/lib/contracts/types";
import { renderWithBrowser } from "@/test-support/render";

const quote: ChatQuote = {
  source_agent_id: 42, source_item_id: "1.0", author: "Agent", created_at: "", text: "Selected text",
};

it("exposes a native jump button and keeps expansion and removal independent", () => {
  const browser = fakeBrowser();
  const open = vi.fn();
  const remove = vi.fn();
  renderWithBrowser(<QuoteBlock quote={quote} testId="quote" expandable onOpenSource={open}
    action={<button type="button" onClick={remove}>Remove quote</button>} />, { browser });
  const card = within(screen.getByTestId("quote"));
  const jump = card.getByRole("button", { name: "Quoted · Agent · Jump to message" });
  const excerpt = card.getByTestId("quote-content");
  expect(jump.tagName).toBe("BUTTON");
  expect(jump.textContent).toBe("Quoted · Agent");
  expect(jump.title).toBe("Quoted · Agent · Jump to message");
  jump.focus();
  expect(document.activeElement).toBe(jump);
  fireEvent.click(jump);
  expect(open).toHaveBeenCalledExactlyOnceWith(excerpt);

  Object.defineProperty(excerpt, "scrollHeight", { value: 120 });
  act(() => browser.sizeWatches.find(({ target }) => target === excerpt)?.fire());
  const expand = card.getByRole("button", { name: "Show full quote" });
  expect(expand.getAttribute("aria-expanded")).toBe("false");
  fireEvent.click(expand);
  const collapse = card.getByRole("button", { name: "Collapse quote" });
  expect(collapse.getAttribute("aria-expanded")).toBe("true");
  fireEvent.click(collapse);
  fireEvent.click(card.getByRole("button", { name: "Remove quote" }));
  expect(remove).toHaveBeenCalledTimes(1);
  expect(open).toHaveBeenCalledTimes(1);
});

it("keeps draft and pending cards static when their source has no navigation action", () => {
  renderWithBrowser(<QuoteBlock quote={quote} testId="pending-quote" />);
  expect(screen.queryByRole("button")).toBeNull();
  expect(screen.getByText("Quoted · Agent")).toBeDefined();
});
