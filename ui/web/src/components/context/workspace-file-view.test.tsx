import { act, cleanup, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";
import type { WorkspaceFileResponse } from "@/lib/contracts/types";
import { deferred } from "@/test-support/deferred";

import { preloadChatMarkdown } from "@/components/content/markdown";
import { WorkspaceFileView } from "./workspace-file-view";
import { renderWithBrowser } from "@/test-support/render";
import { WallClockProvider } from "@/lib/transport/transport-context";

let qc: QueryClient;

function TestWrapper({ children }: { children: ReactNode }) {
  return (
    <WallClockProvider wallNow={() => Date.now()}>
      <QueryClientProvider client={qc}>{children}</QueryClientProvider>
    </WallClockProvider>
  );
}

const root = { kind: "workspace", path: "", agent_id: null } as const;

function response(fields: Omit<WorkspaceFileResponse, "root" | "modified_at"> & { modified_at?: string }): WorkspaceFileResponse {
  return { root, modified_at: "2026-11-07T12:00:00Z", ...fields };
}

function show(path: string, read: () => Promise<WorkspaceFileResponse>, { lineRange, file }: {
  lineRange?: string;
  file?: () => Promise<Blob>;
} = {}) {
  return renderWithBrowser(
    <WorkspaceFileView
      target={{ path, lineRange }}
      user={{ scope: "agent:node:1", choose: vi.fn(), workspace: {
        list: vi.fn(), content: vi.fn(read), file: vi.fn(file ?? (() => Promise.resolve(new Blob(["media"])))),
      } }}
    />,
    { wrapper: TestWrapper },
  );
}

describe("WorkspaceFileView", () => {
  beforeAll(async () => {
    await preloadChatMarkdown();
  });

  beforeEach(() => {
    qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  });

  afterEach(cleanup);

  it("renders source code with line numbers and highlights line range", async () => {
    show("src/main.py", () => Promise.resolve(response({
      path: "src/main.py", name: "main.py", extension: ".py",
      content: "line1\nline2\nline3\nline4\n", size: 24, binary: false,
    })), { lineRange: "2-3" });

    await waitFor(() => {
      expect(screen.getByTestId("workspace-code-content")).toBeTruthy();
    });

    const line2 = screen.getByText("line2").closest("[data-line-number]");
    expect(line2?.getAttribute("data-line-number")).toBe("2");
    expect(line2?.className).toContain("bg-primary/15");

    const line3 = screen.getByText("line3").closest("[data-line-number]");
    expect(line3?.getAttribute("data-line-number")).toBe("3");
    expect(line3?.className).toContain("bg-primary/15");

    const line1 = screen.getByText("line1").closest("[data-line-number]");
    expect(line1?.className).not.toContain("bg-primary/15");
  });

  it("renders markdown files through rich markdown", async () => {
    show("docs/spec.md", () => Promise.resolve(response({
      path: "docs/spec.md", name: "spec.md", extension: ".md",
      content: "# Specification\n\n**Important** rule\n", size: 32, binary: false,
    })));

    await waitFor(() => {
      expect(screen.getByRole("heading", { name: "Specification" })).toBeTruthy();
    });
    expect(screen.getByText("Important")).toBeTruthy();
  });

  it("isolates an incoming reply file whose request settles after the Agent switches", async () => {
    const first = deferred<WorkspaceFileResponse>();
    const latter = deferred<WorkspaceFileResponse>();
    const firstRead = vi.fn((_path: string, _signal: AbortSignal, _source?: string) => first.promise);
    const latterRead = vi.fn((_path: string, _signal: AbortSignal, _source?: string) => latter.promise);
    const resource = "file:///tmp/shared%20name.md#real-heading";
    const fixture = {
      root: { kind: "machine", path: "/", agent_id: null },
      path: "/tmp/shared name.md", name: "shared name.md", extension: ".md", size: 12,
      modified_at: "2026-12-13T00:00:00Z", binary: false,
    } as const;
    const show = (scope: string, sourceItemId: string, content: typeof firstRead) => (
      <WorkspaceFileView key={scope}
        target={{ path: resource, sourceItemId, anchor: "real-heading" }}
        user={{ scope, workspace: { list: vi.fn(), file: vi.fn(), content }, choose: vi.fn() }} />
    );
    const view = renderWithBrowser(show("agent-a:node-a:3", "old-reply", firstRead), { wrapper: TestWrapper });
    const firstSignal = firstRead.mock.calls[0][1];
    expect(firstRead.mock.calls[0][2]).toBe("old-reply");
    view.rerender(show("agent-b:node-b:1", "current-reply", latterRead));
    expect(firstSignal.aborted).toBe(true);
    expect(latterRead.mock.calls[0][2]).toBe("current-reply");
    act(() => { latter.resolve({ ...fixture, content: "# Real heading" }); });
    expect((await screen.findByRole("heading", { name: "Real heading" })).id).toBe("real-heading");
    await act(async () => {
      first.resolve({ ...fixture, content: "# Prior Agent body" });
      await first.promise;
    });
    expect(screen.queryByText("Prior Agent body")).toBeNull();
  });

  it("shows only the content spinner while loading, with no bar or refresh of its own", () => {
    show("assets/logo.png", () => new Promise<never>(() => undefined));

    // meiva:note
    // The view has no bar of its own (the panel bar and path bar own the controls); a load shows
    // only the content spinner.
    expect(screen.queryByTestId("workspace-file-bar")).toBeNull();
    expect(screen.queryByRole("button", { name: "Refresh" })).toBeNull();
    expect(screen.getByRole("status", { name: "Loading…" })).toBeTruthy();
  });

  it("renders images through ZoomableImage from the node's file", async () => {
    show("assets/logo.png", () => Promise.resolve(response({
      path: "assets/logo.png", name: "logo.png", extension: ".png", content: "", size: 100, binary: true,
    })));

    await waitFor(() => {
      const img = screen.getByRole("img", { name: "logo.png" });
      expect(img.getAttribute("src")).toMatch(/^blob:/);
    });

    expect(screen.queryByRole("button", { name: "Refresh" })).toBeNull();
    expect(screen.queryByText("Download file")).toBeNull();
  });

  it("renders video files in the video player from the node's file", async () => {
    show("media/demo.mp4", () => Promise.resolve(response({
      path: "media/demo.mp4", name: "demo.mp4", extension: ".mp4", content: "", size: 10240, binary: true,
    })));

    await waitFor(() => {
      const video = screen.getByTestId("workspace-video-player");
      expect(video.getAttribute("src")).toMatch(/^blob:/);
    });
  });

  it.each([".html", ".htm"])("renders %s files as source code", async (extension) => {
    const { container } = show("research/learning-library.html", () => Promise.resolve(response({
      path: "research/learning-library.html", name: "learning-library.html", extension,
      content: "<!doctype html><html><body><h1>Interactive Report</h1></body></html>", size: 68, binary: false,
    })));

    const code = await screen.findByTestId("workspace-code-content");
    expect(code.textContent).toContain("<h1>Interactive Report</h1>");
    expect(container.querySelector("iframe")).toBeNull();
    expect(screen.queryByText("Download file")).toBeNull();
  });

  it("omits any bottom Download file text link for binary files", async () => {
    show("archive/bundle.bin", () => Promise.resolve(response({
      path: "archive/bundle.bin", name: "bundle.bin", extension: ".bin", content: "", size: 2048, binary: true,
    })));

    expect(await screen.findByText("Binary file (2.0 KB)")).toBeTruthy();
    expect(screen.queryByText("Download file")).toBeNull();
  });
});
