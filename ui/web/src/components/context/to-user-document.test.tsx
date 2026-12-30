import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, screen } from "@testing-library/react";
import { renderWithBrowser } from "@/test-support/render";
import { afterEach, beforeAll, describe, expect, it, vi, beforeEach } from "vitest";
import { fakeBrowser } from "@/lib/browser/testing";
import type { AgentUuid, LiveWorkspaceDocument } from "@/lib/contracts/types";
import { WallClockProvider } from "@/lib/transport/transport-context";

import { preloadChatMarkdown } from "@/components/content/markdown";
import { ToUserDocumentView } from "./to-user-document";

import { resetTransport } from "@/lib/transport/tests/fake-api";
beforeEach(() => {
  resetTransport();
});

beforeAll(async () => {
  await preloadChatMarkdown();
});

const AGENT: AgentUuid = "0190a000-0000-7000-8000-000000000007";

function documentFixture(content: string, modifiedAt: string | null = null): LiveWorkspaceDocument {
  return { content, modified_at: modifiedAt };
}
const HOME = "http://fake.local/?agent_id=7";

function show(value: LiveWorkspaceDocument) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  return renderWithBrowser(
    <WallClockProvider wallNow={() => Date.now()}>
      <QueryClientProvider client={qc}>
        <ToUserDocumentView document={value} failure={null} pending={false} />
      </QueryClientProvider>
    </WallClockProvider>,
    { browser: fakeBrowser({ href: HOME }) },
  );
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("To user Markdown", () => {
  it("strips hostile HTML and unregistered filesystem links", () => {
    const { container } = show(documentFixture('# Status\n\n<style>body{color:red}</style>\n\n<script>alert(1)</script>\n\n[secret](/private/file)\n\n[site](https://example.com)'));
    expect(screen.getByRole("heading", { name: "Status" })).toBeTruthy();
    expect(container.querySelector(".chat-md")!.querySelector("iframe,style,script")).toBeNull();
    expect(screen.queryByRole("link", { name: "secret" })).toBeNull();
    expect(screen.getByText("secret")).toBeTruthy();
    expect(screen.getByRole("link", { name: "site" }).getAttribute("target")).toBe("_blank");
  });

  it("quotes selected rendered markdown as to_user.md", () => {
    let activeRange: Range | null = null;
    const listeners = new Set<() => void>();
    const base = fakeBrowser({ href: HOME });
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
    const onQuote = vi.fn();
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
    const view = renderWithBrowser(
      <WallClockProvider wallNow={() => Date.now()}>
        <QueryClientProvider client={qc}>
          <ToUserDocumentView
            document={documentFixture("## Summary\n\nAll checks are **green**.")}
            failure={null}
            pending={false}
            agentId={AGENT}
            onQuote={onQuote}
          />
        </QueryClientProvider>
      </WallClockProvider>,
      { browser },
    );
    const section = view.container.querySelector("section")!;
    section.getBoundingClientRect = () => ({
      x: 0, y: 0, left: 0, top: 0, right: 600, bottom: 500, width: 600, height: 500, toJSON: () => ({}),
    });
    const headingText = screen.getByRole("heading", { name: "Summary" }).firstChild!;
    const range = document.createRange();
    range.setStart(headingText, 0);
    range.setEnd(headingText, 7);
    range.getBoundingClientRect = () => ({
      x: 20, y: 30, left: 20, top: 30, right: 120, bottom: 50, width: 100, height: 20, toJSON: () => ({}),
    });
    activeRange = range;
    act(() => listeners.forEach((cb) => cb()));
    fireEvent.click(screen.getByRole("button", { name: "Quote selection" }));
    expect(onQuote).toHaveBeenCalledWith({
      kind: "file",
      source_agent_id: AGENT,
      path: "to_user.md",
      text: "## Summary",
    });
  });

  it("keeps cached document visible silently when a background refresh fails", () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
    renderWithBrowser(
      <WallClockProvider wallNow={() => Date.now()}>
        <QueryClientProvider client={qc}>
          <ToUserDocumentView
            document={documentFixture("## Cached Summary")}
            failure={{ status: 503, retryable: true }}
            pending={false}
            onRetry={vi.fn()}
          />
        </QueryClientProvider>
      </WallClockProvider>,
      { browser: fakeBrowser({ href: HOME }) },
    );

    expect(screen.getByRole("heading", { name: "Cached Summary" })).toBeTruthy();
    expect(screen.queryByTestId("document-stale")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("offers Retry only for retryable cold load failures", () => {
    const onRetry = vi.fn();
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
    const view = renderWithBrowser(
      <WallClockProvider wallNow={() => Date.now()}>
        <QueryClientProvider client={qc}>
          <ToUserDocumentView
            document={undefined}
            failure={{ status: 503, retryable: true }}
            pending={false}
            onRetry={onRetry}
          />
        </QueryClientProvider>
      </WallClockProvider>,
      { browser: fakeBrowser({ href: HOME }) },
    );

    expect(screen.getByTestId("document-failure")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(onRetry).toHaveBeenCalledOnce();

    view.rerender(
      <WallClockProvider wallNow={() => Date.now()}>
        <QueryClientProvider client={qc}>
          <ToUserDocumentView
            document={undefined}
            failure={{ status: 403, retryable: false }}
            pending={false}
            onRetry={onRetry}
          />
        </QueryClientProvider>
      </WallClockProvider>,
    );
    expect(screen.getByTestId("document-failure")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });
});
