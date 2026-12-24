import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import type { ComponentProps } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { Composer } from "@/components/conversation/composer";
import type { TimelineView } from "@/components/timeline";
import type { HostQuote } from "@/lib/contracts/types";
import { useLocalSends } from "@/lib/state/local-sends";
import type { LiveContinuationView } from "@/lib/transport/transport-context";

import { cleanupHomePageTest, HomePageBound, makeContinuation, resetHomePageTestState, wrap } from "./page-test-mock";

// meiva:note
// The home surface over the real composer: a quote chosen in the timeline belongs to the composer
// from then on, so no later mount of the composer may bring back one that was sent or removed.
const FIRST = makeContinuation({ address: 305, agent: "0190a000-0000-7000-8000-000000000305" });
const SECOND = makeContinuation({ address: 306, agent: "0190a000-0000-7000-8000-000000000306", label: "Agent #306" });
const QUOTE: HostQuote = {
  source_agent_id: "0190a000-0000-7000-8000-000000000305", source_role: "assistant", source_item_id: "9.0",
  author: "Agent", created_at: "2026-11-17T09:00:00Z", text: "selected context",
};

function QuotingTimeline({ onQuote }: ComponentProps<typeof TimelineView>) {
  return <button type="button" onClick={() => onQuote?.(QUOTE)}>Quote selection</button>;
}

function openHome(submit: LiveContinuationView["submit"]) {
  const first = { ...FIRST, submit };
  const home = (continuation: LiveContinuationView | undefined, selectedAddress = continuation?.address ?? null) => (
    <HomePageBound
      continuation={continuation} selectedAddress={selectedAddress}
      Composer={Composer} TimelineView={QuotingTimeline}
    />
  );
  const view = wrap(home(first));
  return {
    showFirst: () => view.rerender(home(first)),
    showSecond: () => view.rerender(home(SECOND)),
    loseFirst: () => view.rerender(home(undefined, first.address)),
  };
}

const quote = () => screen.queryByTestId("composer-quote");
const chooseQuote = () => fireEvent.click(screen.getByRole("button", { name: "Quote selection" }));
const send = (text: string) => {
  fireEvent.change(screen.getByTestId("composer-input"), { target: { value: text } });
  fireEvent.click(screen.getByTestId("composer-send"));
};

beforeEach(resetHomePageTestState);
afterEach(() => {
  cleanupHomePageTest();
  useLocalSends.getState().clear();
});

it("does not bring a sent quote back after visiting another conversation", async () => {
  const submit = vi.fn<LiveContinuationView["submit"]>().mockResolvedValue(true);
  const home = openHome(submit);
  chooseQuote();
  expect(quote()?.textContent).toContain("selected context");
  send("explain");
  expect(submit.mock.calls[0][3]).toEqual(QUOTE);
  expect(quote()).toBeNull();
  await act(() => Promise.resolve());

  home.showSecond();
  expect(quote()).toBeNull();
  home.showFirst();
  expect(quote()).toBeNull();
});

it("does not bring a sent quote back when its conversation leaves the list and returns", async () => {
  const home = openHome(vi.fn<LiveContinuationView["submit"]>().mockResolvedValue(true));
  chooseQuote();
  send("explain");
  await act(() => Promise.resolve());

  home.loseFirst();
  home.showFirst();
  expect(quote()).toBeNull();
});

it("does not bring a removed quote back after visiting another conversation", () => {
  const home = openHome(vi.fn<LiveContinuationView["submit"]>().mockResolvedValue(true));
  chooseQuote();
  fireEvent.click(screen.getByRole("button", { name: "Remove quote" }));

  home.showSecond();
  home.showFirst();
  expect(quote()).toBeNull();
});

it("keeps an unsent quote with its own conversation", () => {
  const home = openHome(vi.fn<LiveContinuationView["submit"]>().mockResolvedValue(true));
  chooseQuote();
  home.showSecond();
  expect(quote()).toBeNull();
  home.showFirst();
  expect(quote()?.textContent).toContain("selected context");
});

it("returns the quote of a send that failed while another conversation was open", async () => {
  let fail: (ok: boolean) => void = () => undefined;
  const submit = vi.fn<LiveContinuationView["submit"]>(() => new Promise((resolve) => { fail = resolve; }));
  const home = openHome(submit);
  chooseQuote();
  send("explain");
  home.showSecond();
  await act(async () => { fail(false); await Promise.resolve(); });
  expect(quote()).toBeNull();

  home.showFirst();
  await waitFor(() => expect(quote()?.textContent).toContain("selected context"));
  expect(screen.getByTestId<HTMLTextAreaElement>("composer-input").value).toBe("explain");
});
