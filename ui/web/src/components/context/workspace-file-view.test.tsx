import { act, cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";
import type { WorkspaceFileResponse } from "@/lib/contracts/types";
import { deferred } from "@/test-support/deferred";

import { preloadChatMarkdown } from "@/components/content/markdown";
import { FILE_REFRESH_MS, WorkspaceFileView } from "./workspace-file-view";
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

function show(path: string, read: () => Promise<WorkspaceFileResponse>) {
  return renderWithBrowser(
    <WorkspaceFileView
      target={{ path }}
      user={{ scope: "agent:node:1", choose: vi.fn(), workspace: {
        list: vi.fn(), content: vi.fn(read), url: vi.fn((target: string) => `/media?path=${target}`),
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

  it("follows an SVG on disk until it cannot be shown, and then waits for Refresh", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const svg = (second: number) => response({
        path: "assets/plot.svg", name: "plot.svg", extension: ".svg", content: "<svg", size: 4, binary: false,
        modified_at: `2026-11-07T12:00:0${second}Z`,
      });
      const read = vi.fn<() => Promise<WorkspaceFileResponse>>().mockResolvedValueOnce(svg(1)).mockResolvedValue(svg(2));
      show("assets/plot.svg", read);
      await screen.findByRole("img", { name: "plot.svg" });
      await act(() => vi.advanceTimersByTimeAsync(FILE_REFRESH_MS + 100));
      const image = screen.getByRole("img", { name: "plot.svg" });
      expect(image.getAttribute("src")).toContain(encodeURIComponent("12:00:02Z"));

      fireEvent.error(image);
      await screen.findByText("This file could not be loaded or played.");
      const reads = read.mock.calls.length;
      await act(() => vi.advanceTimersByTimeAsync(3 * FILE_REFRESH_MS));
      expect(read).toHaveBeenCalledTimes(reads);
      expect(screen.getByText("This file could not be loaded or played.")).toBeTruthy();

      fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
      expect(await screen.findByRole("img", { name: "plot.svg" })).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });

  it("renders .html files as source code, not as a page", async () => {
    const { container } = show("research/learning-library.html", () => Promise.resolve(response({
      path: "research/learning-library.html", name: "learning-library.html", extension: ".html",
      content: "<!doctype html><html><body><h1>Interactive Report</h1></body></html>", size: 68, binary: false,
    })));

    const code = await screen.findByTestId("workspace-code-content");
    expect(code.textContent).toContain("<h1>Interactive Report</h1>");
    expect(container.querySelector("iframe")).toBeNull();
    expect(screen.queryByText("Download file")).toBeNull();
  });
});
