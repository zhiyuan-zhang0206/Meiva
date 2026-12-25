import { act, cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";
import type { WorkspaceFileResponse } from "@/lib/contracts/types";
import { deferred } from "@/test-support/deferred";

import { preloadChatMarkdown } from "@/components/content/markdown";
import { fakeBrowser, type FakeBrowser } from "@/lib/browser/testing";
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

function show(path: string, read: () => Promise<WorkspaceFileResponse>, browser?: FakeBrowser) {
  return renderWithBrowser(
    <WorkspaceFileView
      target={{ path }}
      user={{ scope: "agent:node:1", choose: vi.fn(), workspace: {
        list: vi.fn(), content: vi.fn(read), url: vi.fn((target: string) => `/media?path=${target}`),
      } }}
    />,
    { wrapper: TestWrapper, browser },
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
        user={{ scope, workspace: { list: vi.fn(), url: vi.fn(), content }, choose: vi.fn() }} />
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

  it("renders images through ZoomableImage from the node's file", async () => {
    show("assets/logo.png", () => Promise.resolve(response({
      path: "assets/logo.png", name: "logo.png", extension: ".png", content: "", size: 100, binary: true,
    })));

    await waitFor(() => {
      const img = screen.getByRole("img", { name: "logo.png" });
      expect(img.getAttribute("src")).toContain("/media?path=assets/logo.png&v=");
    });

    expect(screen.queryByRole("button", { name: "Refresh" })).toBeNull();
    expect(screen.queryByText("Download file")).toBeNull();
  });

  it("wraps .svg files as image/svg+xml blobs for ZoomableImage and its lightbox", async () => {
    const svgBody = '<svg xmlns="http://www.w3.org/2000/svg" width="756pt" height="561.6pt" viewBox="0 0 756 561.6"></svg>';
    const fetchMock = vi.fn(() =>
      Promise.resolve(
        new Response(new Blob([svgBody], { type: "application/octet-stream" }), {
          status: 200,
          headers: { "Content-Type": "application/octet-stream" },
        }),
      ),
    );
    const browser = fakeBrowser({ fetch: fetchMock });
    const createdBlobs: Blob[] = [];
    const origCreate = browser.objectUrls.create.bind(browser.objectUrls);
    browser.objectUrls.create = (blob) => {
      createdBlobs.push(blob);
      return origCreate(blob);
    };

    renderWithBrowser(
      <WorkspaceFileView
        target={{ path: "charts/plot.svg" }}
        user={{
          scope: "agent:node:1",
          choose: vi.fn(),
          workspace: {
            list: vi.fn(),
            content: vi.fn(() =>
              Promise.resolve(
                response({
                  path: "charts/plot.svg",
                  name: "plot.svg",
                  extension: ".svg",
                  content: svgBody,
                  size: svgBody.length,
                  binary: false,
                }),
              ),
            ),
            url: vi.fn((target: string) => `/media?path=${target}`),
          },
        }}
      />,
      { wrapper: TestWrapper, browser },
    );

    const img = await screen.findByRole("img", { name: "plot.svg" });
    const src = img.getAttribute("src");
    expect(src).toMatch(/^blob:/);
    expect(createdBlobs).toHaveLength(1);
    expect(createdBlobs[0].type).toBe("image/svg+xml");
    expect(fetchMock).toHaveBeenCalledWith(
      expect.stringContaining("/media?path=charts/plot.svg&v="),
      expect.objectContaining({ credentials: "same-origin" }),
    );

    fireEvent.click(screen.getByTestId("zoomable-image"));
    const lightbox = await screen.findByTestId("image-lightbox");
    expect(lightbox.querySelector("img")?.getAttribute("src")).toBe(src);
  });

  it("reports the node's reason when fetching an SVG fails and retries on Refresh", async () => {
    const svgFile = response({
      path: "charts/plot.svg",
      name: "plot.svg",
      extension: ".svg",
      content: "<svg/>",
      size: 6,
      binary: false,
    });
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(new Response("unavailable", { status: 503 }))
      .mockResolvedValueOnce(
        new Response(new Blob(["<svg xmlns=\"http://www.w3.org/2000/svg\"/>"], { type: "application/octet-stream" }), {
          status: 200,
          headers: { "Content-Type": "application/octet-stream" },
        }),
      );
    const read = vi
      .fn<() => Promise<WorkspaceFileResponse>>()
      .mockResolvedValueOnce(svgFile)
      .mockRejectedValueOnce(new Error("The agent's host is temporarily unreachable."))
      .mockResolvedValue(svgFile);
    show("charts/plot.svg", read, fakeBrowser({ fetch: fetchMock }));

    expect(await screen.findByText("The agent's host is temporarily unreachable.")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    const img = await screen.findByRole("img", { name: "plot.svg" });
    expect(img.getAttribute("src")).toMatch(/^blob:/);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("ends a video's request when its view goes away", async () => {
    const load = vi.fn();
    const view = show("media/demo.mp4", () => Promise.resolve(response({
      path: "media/demo.mp4", name: "demo.mp4", extension: ".mp4", content: "", size: 10240, binary: true,
    })));
    const video = await screen.findByTestId("workspace-video-player");
    Object.assign(video, { load });
    view.unmount();
    expect(video.getAttribute("src")).toBeNull();
    expect(load).toHaveBeenCalled();
  });

  it("shows the node's reason when a video's bytes cannot be read, and loads it again on Refresh", async () => {
    const video = response({
      path: "media/demo.mp4", name: "demo.mp4", extension: ".mp4", content: "", size: 10240, binary: true,
    });
    const read = vi.fn<() => Promise<WorkspaceFileResponse>>()
      .mockResolvedValueOnce(video)
      .mockRejectedValueOnce(new Error("The agent's host is temporarily unreachable."))
      .mockResolvedValue(video);
    show("media/demo.mp4", read);

    fireEvent.error(await screen.findByTestId("workspace-video-player"));
    expect(await screen.findByText("The agent's host is temporarily unreachable.")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    expect(await screen.findByTestId("workspace-video-player")).toBeTruthy();
  });

  it("renders .html and .htm files inside a sandboxed preview iframe, including large binary HTML", async () => {
    for (const [path, name, extension, binary, size] of [
      ["research/learning-library.html", "learning-library.html", ".html", false, 68],
      ["paper/icml_paper_zh.HTM", "icml_paper_zh.HTM", ".htm", true, 9_090_000],
    ] as const) {
      show(path, () => Promise.resolve(response({
        path, name, extension, content: binary ? "" : "<!doctype html><html><body><h1>Interactive Report</h1></body></html>", size, binary,
      })));

      const frame = await screen.findByTestId("workspace-html");
      expect(frame.tagName).toBe("IFRAME");
      expect(frame.getAttribute("src")).toContain(`/media?path=${path}&v=`);
      expect(frame.getAttribute("src")).toContain("&preview=1");
      const sandbox = frame.getAttribute("sandbox") ?? "";
      expect(sandbox).toContain("allow-scripts");
      expect(sandbox).not.toContain("allow-same-origin");
      expect(sandbox).not.toContain("allow-top-navigation");
      expect(frame.getAttribute("referrerpolicy")).toBe("no-referrer");
      expect(screen.queryByTestId("workspace-code-content")).toBeNull();
      cleanup();
    }
  });

  it("renders .html files with a line range as highlighted source code", async () => {
    renderWithBrowser(
      <WorkspaceFileView
        target={{ path: "research/learning-library.html", lineRange: "10" }}
        user={{
          scope: "agent:node:1",
          choose: vi.fn(),
          workspace: {
            list: vi.fn(),
            content: vi.fn(() => Promise.resolve(response({
              path: "research/learning-library.html", name: "learning-library.html", extension: ".html",
              content: "<!doctype html><html><body><h1>Interactive Report</h1></body></html>", size: 68, binary: false,
            }))),
            url: vi.fn((target: string) => `/media?path=${target}`),
          },
        }}
      />,
      { wrapper: TestWrapper },
    );

    const code = await screen.findByTestId("workspace-code-content");
    expect(code.textContent).toContain("<h1>Interactive Report</h1>");
    expect(screen.queryByTestId("workspace-html")).toBeNull();
  });
});
