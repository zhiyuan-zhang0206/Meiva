import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, screen } from "@testing-library/react";
import { renderWithBrowser } from "@/test-support/render";
import { afterEach, beforeAll, describe, expect, it, vi, beforeEach } from "vitest";
import { fakeBrowser } from "@/lib/browser/testing";
import type { LiveWorkspaceDocument } from "@/lib/contracts/types";
import { ApiError } from "@/lib/transport/api";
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

function document(content: string, modifiedAt: string | null = null): LiveWorkspaceDocument {
  return { content, modified_at: modifiedAt };
}
const HOME = "http://fake.local/?agent_id=7";

function show(value: LiveWorkspaceDocument | undefined, { failure = null }: { failure?: unknown } = {}) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  return renderWithBrowser(
    <WallClockProvider wallNow={() => Date.now()}>
      <QueryClientProvider client={qc}>
        <ToUserDocumentView document={value} failure={failure} pending={false} />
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
  it("keeps the shared theme, strips hostile HTML and unregistered filesystem links", () => {
    const { container } = show(document('# Status\n\n<style>body{color:red}</style>\n\n<script>alert(1)</script>\n\n[secret](/private/file)\n\n[site](https://example.com)'));
    expect(screen.getByRole("heading", { name: "Status" })).toBeTruthy();
    expect(container.querySelector(".chat-md.font-sans")).toBeTruthy();
    expect(container.querySelector(".chat-md")!.querySelector("iframe,style,script")).toBeNull();
    expect(screen.queryByRole("link", { name: "secret" })).toBeNull();
    expect(screen.getByText("secret")).toBeTruthy();
    expect(screen.getByRole("link", { name: "site" }).getAttribute("target")).toBe("_blank");
  });
  it("is only the reading area: no bar, home, back or refresh of its own", () => {
    show(document("body"));
    expect(screen.queryByTestId("document-bar")).toBeNull();
    for (const name of ["Home", "Back", "Refresh"]) expect(screen.queryByRole("button", { name })).toBeNull();
  });
});

describe("To user refusals", () => {
  // meiva:note
  // A refusal the server called permanent reads differently from one it called temporary: the copy
  // follows the response's retryable field, never the status (user 2026-10-28).
  // meiva:link ui/web/src/docs/frontend-state/shared-context/shared-context.md
  it("tells a permanent refusal from one worth retrying", () => {
    show(undefined, {
      failure: new ApiError(422, "unreadable", { code: "http_422", retryable: false }),
    });
    const permanent = screen.getByTestId("document-failure").textContent;
    cleanup();
    show(undefined, {
      failure: new ApiError(503, "unavailable", { code: "http_503", retryable: true }),
    });
    const retryable = screen.getByTestId("document-failure").textContent;
    expect(retryable).toContain("unavailable");
    expect(retryable).not.toBe(permanent);
  });
});
