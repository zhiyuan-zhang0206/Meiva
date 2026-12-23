import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, screen } from "@testing-library/react";
import { renderWithBrowser } from "@/test-support/render";
import { afterEach, beforeAll, describe, expect, it, vi, beforeEach } from "vitest";
import { fakeBrowser } from "@/lib/browser/testing";
import type { LiveWorkspaceDocument } from "@/lib/contracts/types";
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
    const { container } = show(document('# Status\n\n<style>body{color:red}</style>\n\n<script>alert(1)</script>\n\n[secret](/private/file)\n\n[site](https://example.com)'));
    expect(screen.getByRole("heading", { name: "Status" })).toBeTruthy();
    expect(container.querySelector(".chat-md")!.querySelector("iframe,style,script")).toBeNull();
    expect(screen.queryByRole("link", { name: "secret" })).toBeNull();
    expect(screen.getByText("secret")).toBeTruthy();
    expect(screen.getByRole("link", { name: "site" }).getAttribute("target")).toBe("_blank");
  });
});
