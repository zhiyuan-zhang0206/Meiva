import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import type { ComponentProps } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { QuoteBlock } from "@/components/content/quote-block";
import { Composer } from "@/components/conversation/composer";
import type { TimelineView } from "@/components/timeline";
import { fakeBrowser } from "@/lib/browser/testing";
import type { HostFileQuote, HostMessageQuote } from "@/lib/contracts/types";
import { useLocalSends } from "@/lib/state/local-sends";
import { PageProvider, WallClockProvider, type LiveContinuationView } from "@/lib/transport/transport-context";
import { fakePagePort } from "@/test-support/page";
import { renderWithBrowser } from "@/test-support/render";

import { cleanupHomePageTest, HomePageBound, makeContinuation, resetHomePageTestState, wrap } from "./page-test-mock";

// meiva:note
// The home surface over the real composer: a quote chosen in the timeline belongs to the composer
// from then on, so no later mount of the composer may bring back one that was sent or removed.
const FIRST = makeContinuation({ address: 305, agent: "0190a000-0000-7000-8000-000000000305" });
const SECOND = makeContinuation({ address: 306, agent: "0190a000-0000-7000-8000-000000000306", label: "Agent #306" });
const QUOTE: HostMessageQuote = {
  source_agent_id: "0190a000-0000-7000-8000-000000000305", source_role: "assistant", source_item_id: "9.0",
  author: "Agent", created_at: "2026-11-17T09:00:00Z", text: "selected context",
};
const FILE_QUOTE: HostFileQuote = {
  kind: "file",
  source_agent_id: "0190a000-0000-7000-8000-000000000305",
  path: "to_user.md",
  text: "status line",
};
const CODE_QUOTE: HostFileQuote = {
  kind: "file",
  source_agent_id: "0190a000-0000-7000-8000-000000000305",
  path: "src/app.py",
  line_range: "L10-L12",
  text: "```python\nx = 1\n```",
};

function QuotingTimeline({ onQuote, onOpenFileQuote }: ComponentProps<typeof TimelineView>) {
  return (
    <div>
      <button type="button" onClick={() => onQuote?.(QUOTE)}>Quote selection</button>
      <button type="button" onClick={() => onQuote?.(FILE_QUOTE)}>Quote to_user.md</button>
      <QuoteBlock quote={FILE_QUOTE} testId="sent-file-quote" onOpenSource={() => onOpenFileQuote?.(FILE_QUOTE)} />
      <QuoteBlock quote={CODE_QUOTE} testId="sent-code-quote" onOpenSource={() => onOpenFileQuote?.(CODE_QUOTE)} />
    </div>
  );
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

it("renders file quote labels, submits file quotes, and navigates to to_user.md or code line ranges", async () => {
  const submit = vi.fn<LiveContinuationView["submit"]>().mockResolvedValue(true);
  const openWorkspaceFile = vi.fn();
  const setContextOpen = vi.fn();
  const first = {
    ...FIRST,
    inspector: { node: "mini", harness: "codex" },
    submit,
    openWorkspaceFile,
  };
  wrap(
    <HomePageBound
      continuation={first}
      selectedAddress={first.address}
      contextPanel={{ open: false, setOpen: setContextOpen }}
      Composer={Composer}
      TimelineView={QuotingTimeline}
    />,
  );

  fireEvent.click(screen.getByRole("button", { name: "Quote to_user.md" }));
  expect(quote()?.textContent).toContain("Quoted · to_user.md");
  send("update this");
  expect(submit.mock.calls[0][3]).toEqual(FILE_QUOTE);
  await act(() => Promise.resolve());

  const openSummary = screen.getByRole("button", { name: "Quoted · to_user.md · Open file" });
  expect(openSummary.textContent).toBe("Quoted · to_user.md");
  expect(openSummary.title).toBe("Quoted · to_user.md · Open file");
  fireEvent.click(openSummary);
  expect(openWorkspaceFile).toHaveBeenLastCalledWith(undefined);
  expect(setContextOpen).toHaveBeenLastCalledWith(true);

  fireEvent.click(screen.getByRole("button", { name: "Quoted · src/app.py#L10-L12 · Open file" }));
  expect(openWorkspaceFile).toHaveBeenLastCalledWith("src/app.py", "10-12", undefined, undefined);
  expect(setContextOpen).toHaveBeenLastCalledWith(true);
});

it("closes the mobile context overlay when quoting from the shared context panel", async () => {
  let activeRange: Range | null = null;
  const listeners = new Set<() => void>();
  const base = fakeBrowser();
  const browser = {
    ...base,
    selection: {
      ...base.selection,
      read: () => activeRange,
      subscribe: (_root: Element, onChange: () => void) => {
        listeners.add(onChange);
        return () => {
          listeners.delete(onChange);
        };
      },
    },
  };
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  const first = makeContinuation({
    address: 305,
    agent: "0190a000-0000-7000-8000-000000000305",
    inspector: { node: "mini", harness: "codex" },
    readDocument: () => Promise.resolve({ content: "## Mobile note", modified_at: "2026-12-13T08:00:00Z" }),
  });
  renderWithBrowser(
    <PageProvider page={fakePagePort()}>
      <WallClockProvider wallNow={() => Date.now()}>
        <QueryClientProvider client={qc}>
          <HomePageBound
            continuation={first}
            selectedAddress={first.address}
            breakpoint={{ isLarge: false, isNarrow: true }}
            Composer={Composer}
            TimelineView={QuotingTimeline}
          />
        </QueryClientProvider>
      </WallClockProvider>
    </PageProvider>,
    { browser },
  );

  fireEvent.click(screen.getByTestId("context-panel-toggle"));
  const heading = await screen.findByRole("heading", { name: "Mobile note" });
  expect(heading).toBeTruthy();
  const docSection = heading.closest("section")!;
  docSection.getBoundingClientRect = () => ({
    x: 0, y: 0, left: 0, top: 0, right: 390, bottom: 844, width: 390, height: 844, toJSON: () => ({}),
  });
  const range = document.createRange();
  range.setStart(heading.firstChild!, 0);
  range.setEnd(heading.firstChild!, 6);
  range.getBoundingClientRect = () => ({
    x: 16, y: 24, left: 16, top: 24, right: 120, bottom: 44, width: 104, height: 20, toJSON: () => ({}),
  });
  activeRange = range;
  act(() => listeners.forEach((cb) => cb()));
  fireEvent.click(await within(docSection).findByRole("button", { name: "Quote selection" }));
  await waitFor(() => expect(screen.queryByRole("heading", { name: "Mobile note" })).toBeNull());
  expect(quote()?.textContent).toContain("Quoted · to_user.md");
  expect(quote()?.textContent).toContain("Mobile");
});
