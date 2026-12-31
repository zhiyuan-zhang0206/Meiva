import { act, cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";
import type { AgentUuid, WorkspaceFileResponse } from "@/lib/contracts/types";
import { deferred } from "@/test-support/deferred";
import { HTML_SELECTION_CLEAR_TYPE, HTML_SELECTION_MESSAGE_TYPE } from "@/components/quote/quote-popover";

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

const preview = (path: string) => Promise.resolve({ url: `/api/preview/grant/${path}`, basePath: "" });

function show(path: string, read: () => Promise<WorkspaceFileResponse>, browser?: FakeBrowser) {
  return renderWithBrowser(
    <WorkspaceFileView
      target={{ path }}
      user={{ scope: "agent:node:1", choose: vi.fn(), workspace: {
        list: vi.fn(), preview, content: vi.fn(read), url: vi.fn((target: string) => `/media?path=${target}`),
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
        user={{ scope, workspace: { list: vi.fn(), preview, url: vi.fn(), content }, choose: vi.fn() }} />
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
            list: vi.fn(), preview,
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
      expect(frame.getAttribute("src")).toContain(`/api/preview/grant/${path}?v=`);
      const sandbox = frame.getAttribute("sandbox") ?? "";
      expect(sandbox).toContain("allow-scripts");
      expect(sandbox).not.toContain("allow-same-origin");
      expect(sandbox).not.toContain("allow-top-navigation");
      expect(frame.getAttribute("referrerpolicy")).toBe("no-referrer");
      expect(frame.className).not.toContain("bg-white");
      expect(frame.className).toContain("bg-transparent");
      expect(screen.queryByTestId("workspace-code-content")).toBeNull();
      cleanup();
    }
  });

  it("hides the HTML preview behind a loading state until onLoad, keeps it visible on same-file refresh, and resets on file switch", async () => {
    const fileA = response({
      path: "reports/a.html", name: "a.html", extension: ".html",
      content: "<h1>A</h1>", size: 10, binary: false, modified_at: "2026-12-25T10:00:00Z",
    });
    const fileARefreshed = response({
      path: "reports/a.html", name: "a.html", extension: ".html",
      content: "<h1>A2</h1>", size: 11, binary: false, modified_at: "2026-12-25T10:01:00Z",
    });
    const fileB = response({
      path: "reports/b.html", name: "b.html", extension: ".html",
      content: "<h1>B</h1>", size: 10, binary: false, modified_at: "2026-12-25T10:02:00Z",
    });
    const content = vi.fn((path: string) => {
      if (path === "reports/b.html") return Promise.resolve(fileB);
      return Promise.resolve(content.mock.calls.filter(([p]) => p === "reports/a.html").length > 1 ? fileARefreshed : fileA);
    });
    const previewSpy = vi.fn((path: string) => Promise.resolve({ url: `/api/preview/grant/${path}`, basePath: "" }));
    const workspace = {
      list: vi.fn(), preview: previewSpy,
      content,
      url: vi.fn((target: string) => `/media?path=${target}`),
    };
    const view = renderWithBrowser(
      <WorkspaceFileView
        target={{ path: "reports/a.html" }}
        user={{ scope: "agent:node:1", choose: vi.fn(), workspace }}
      />,
      { wrapper: TestWrapper },
    );

    const frame = await screen.findByTestId("workspace-html");
    expect(frame.className).not.toContain("bg-white");
    expect(frame.className).toContain("invisible");
    expect(screen.getByTestId("workspace-html-loading")).toBeTruthy();

    fireEvent.load(frame);
    expect(frame.className).not.toContain("invisible");
    expect(screen.queryByTestId("workspace-html-loading")).toBeNull();
    expect(previewSpy).toHaveBeenCalledTimes(1);

    // Same-file hot refresh updates the version without re-minting the preview grant,
    // hiding the frame, or flashing the spinner.
    await act(async () => {
      await qc.invalidateQueries({ queryKey: ["workspace-file", "agent:node:1", "reports/a.html"] });
    });
    await waitFor(() => {
      expect(screen.getByTestId("workspace-html").getAttribute("src")).toBe(
        "/api/preview/grant/reports/a.html?v=2026-12-25T10%3A01%3A00Z",
      );
    });
    expect(previewSpy).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("workspace-html").className).not.toContain("invisible");
    expect(screen.queryByTestId("workspace-html-loading")).toBeNull();

    // Switching to another HTML file resets the loaded state until the new frame loads.
    view.rerender(
      <WorkspaceFileView
        target={{ path: "reports/b.html" }}
        user={{ scope: "agent:node:1", choose: vi.fn(), workspace }}
      />,
    );
    const frameB = await waitFor(() => {
      const el = screen.getByTestId("workspace-html");
      expect(el.getAttribute("src")).toContain("reports/b.html");
      return el;
    });
    expect(previewSpy).toHaveBeenCalledTimes(2);
    expect(frameB.className).toContain("invisible");
    expect(screen.getByTestId("workspace-html-loading")).toBeTruthy();

    fireEvent.load(frameB);
    expect(frameB.className).not.toContain("invisible");
    expect(screen.queryByTestId("workspace-html-loading")).toBeNull();
  });

  it.each(["", "/outside/site"])("only follows the current frame inside the granted directory %s", async (basePath) => {
    const choose = vi.fn();
    const preview = vi.fn(() => Promise.resolve({ url: "/api/preview/grant/index.html", basePath }));
    const workspace = {
      list: vi.fn(), preview, url: vi.fn(),
      content: vi.fn(() => Promise.resolve(response({
        path: "index.html", name: "index.html", extension: ".html", content: "", size: 0, binary: false,
      }))),
    };
    renderWithBrowser(
      <WorkspaceFileView
        target={{ path: "index.html#part", anchor: "part", sourceItemId: "reply", via: ["site/notes.md"] }}
        user={{ scope: "agent:node:1", choose, workspace }}
      />, { wrapper: TestWrapper },
    );
    const frame = await screen.findByTestId<HTMLIFrameElement>("workspace-html");
    expect(frame.src).toMatch(/#part$/);
    // Happy DOM disables iframe page loading. Supply the frame's message source locally.
    const frameWindow = { postMessage: vi.fn() } as unknown as Window;
    Object.defineProperty(frame, "contentWindow", { value: frameWindow, configurable: true });
    const post = (source: Window, path: string) => {
      window.dispatchEvent(new MessageEvent("message", {
        source, data: { type: "meiva:html-navigate", path, anchor: "first section" },
      }));
    };
    post(window, "outside.html");
    for (const bad of ["", "../private", "a/../../private", "/etc/file", "~/secret", "a\\b", "a\n"]) {
      post(frameWindow, bad);
    }
    expect(choose).not.toHaveBeenCalled();
    post(frameWindow, "reports/a #%.md");
    expect(choose).toHaveBeenCalledWith(
      `${basePath ? basePath + "/" : ""}reports/a%20%23%25.md#first%20section`, undefined, "reply",
    );
    expect(preview).toHaveBeenCalledOnce();
    expect(workspace.url).not.toHaveBeenCalled();
  });

  it("renders .html files with a line range as highlighted source code", async () => {
    renderWithBrowser(
      <WorkspaceFileView
        target={{ path: "research/learning-library.html", lineRange: "10" }}
        user={{
          scope: "agent:node:1",
          choose: vi.fn(),
          workspace: {
            list: vi.fn(), preview,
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

  function controlledSelection() {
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
    return {
      browser,
      select(range: Range) {
        range.getBoundingClientRect = () => ({
          x: 20, y: 30, left: 20, top: 30, right: 120, bottom: 50, width: 100, height: 20, toJSON: () => ({}),
        });
        activeRange = range;
        act(() => listeners.forEach((cb) => cb()));
      },
    };
  }

  it("quotes workspace markdown, strips synthetic host-doc ids, and preserves real timeline provenance", async () => {
    const agent: AgentUuid = "0190a000-0000-7000-8000-000000000007";
    const onQuote = vi.fn();
    const sel = controlledSelection();
    const view = renderWithBrowser(
      <WorkspaceFileView
        target={{ path: "docs/notes.md", sourceItemId: `host-doc:${agent}:0:to-user` }}
        agentId={agent}
        onQuote={onQuote}
        user={{
          scope: "agent:node:1",
          choose: vi.fn(),
          workspace: {
            list: vi.fn(), preview,
            content: vi.fn(() => Promise.resolve(response({
              path: "docs/notes.md", name: "notes.md", extension: ".md",
              content: "## Notes\n\nBody text", size: 20, binary: false,
            }))),
            url: vi.fn((target: string) => `/media?path=${target}`),
          },
        }}
      />,
      { wrapper: TestWrapper, browser: sel.browser },
    );
    const heading = await screen.findByRole("heading", { name: "Notes" });
    view.container.querySelector("section")!.getBoundingClientRect = () => ({
      x: 0, y: 0, left: 0, top: 0, right: 600, bottom: 500, width: 600, height: 500, toJSON: () => ({}),
    });
    const range = document.createRange();
    range.setStart(heading.firstChild!, 0);
    range.setEnd(heading.firstChild!, 5);
    sel.select(range);
    fireEvent.click(screen.getByRole("button", { name: "Quote selection" }));
    expect(onQuote).toHaveBeenCalledWith({
      kind: "file",
      source_agent_id: agent,
      path: "docs/notes.md",
      text: "## Notes",
    });
    cleanup();

    const onLinkedQuote = vi.fn();
    const sel2 = controlledSelection();
    const view2 = renderWithBrowser(
      <WorkspaceFileView
        target={{ path: "/tmp/shared.md", sourceItemId: "pub:r1", via: ["docs/index.md"] }}
        agentId={agent}
        onQuote={onLinkedQuote}
        user={{
          scope: "agent:node:1",
          choose: vi.fn(),
          workspace: {
            list: vi.fn(), preview,
            content: vi.fn(() => Promise.resolve({
              root: { kind: "machine" as const, path: "/", agent_id: null },
              path: "/tmp/shared.md", name: "shared.md", extension: ".md",
              content: "Linked line", size: 11, binary: false, modified_at: "2026-11-07T12:00:00Z",
            })),
            url: vi.fn((target: string) => `/media?path=${target}`),
          },
        }}
      />,
      { wrapper: TestWrapper, browser: sel2.browser },
    );
    const text = await screen.findByText("Linked line");
    view2.container.querySelector("section")!.getBoundingClientRect = () => ({
      x: 0, y: 0, left: 0, top: 0, right: 600, bottom: 500, width: 600, height: 500, toJSON: () => ({}),
    });
    const r2 = document.createRange();
    r2.setStart(text.firstChild!, 0);
    r2.setEnd(text.firstChild!, 6);
    sel2.select(r2);
    fireEvent.click(screen.getByRole("button", { name: "Quote selection" }));
    expect(onLinkedQuote).toHaveBeenCalledWith({
      kind: "file",
      source_agent_id: agent,
      path: "/tmp/shared.md",
      text: "Linked",
      source_item_id: "pub:r1",
      via: ["docs/index.md"],
    });
  });

  it("disables quoting for non-workspace files opened without a timeline source_item_id", async () => {
    const agent: AgentUuid = "0190a000-0000-7000-8000-000000000007";
    const onQuote = vi.fn();
    const sel = controlledSelection();
    renderWithBrowser(
      <WorkspaceFileView
        target={{ path: "/tmp/outside.md" }}
        agentId={agent}
        onQuote={onQuote}
        user={{
          scope: "agent:node:1",
          choose: vi.fn(),
          workspace: {
            list: vi.fn(), preview,
            content: vi.fn(() => Promise.resolve({
              root: { kind: "machine" as const, path: "/", agent_id: null },
              path: "/tmp/outside.md", name: "outside.md", extension: ".md",
              content: "Outside note", size: 12, binary: false, modified_at: "2026-11-07T12:00:00Z",
            })),
            url: vi.fn((target: string) => `/media?path=${target}`),
          },
        }}
      />,
      { wrapper: TestWrapper, browser: sel.browser },
    );
    const text = await screen.findByText("Outside note");
    const r = document.createRange();
    r.selectNodeContents(text);
    sel.select(r);
    expect(screen.queryByTestId("quote-selection-popover")).toBeNull();
  });

  it("quotes source code lines with fenced markdown and exact line_range", async () => {
    const agent: AgentUuid = "0190a000-0000-7000-8000-000000000007";
    const onQuote = vi.fn();
    const sel = controlledSelection();
    const view = renderWithBrowser(
      <WorkspaceFileView
        target={{ path: "src/app.py" }}
        agentId={agent}
        onQuote={onQuote}
        user={{
          scope: "agent:node:1",
          choose: vi.fn(),
          workspace: {
            list: vi.fn(), preview,
            content: vi.fn(() => Promise.resolve(response({
              path: "src/app.py", name: "app.py", extension: ".py",
              content: "x = 1\ny = '```'\nreturn x", size: 24, binary: false,
            }))),
            url: vi.fn((target: string) => `/media?path=${target}`),
          },
        }}
      />,
      { wrapper: TestWrapper, browser: sel.browser },
    );
    const code = await screen.findByTestId("workspace-code-content");
    view.container.querySelector("section")!.getBoundingClientRect = () => ({
      x: 0, y: 0, left: 0, top: 0, right: 600, bottom: 500, width: 600, height: 500, toJSON: () => ({}),
    });
    const line1 = code.querySelector('[data-line-number="1"] [data-code-line]')!;
    const line2 = code.querySelector('[data-line-number="2"] [data-code-line]')!;
    const r = document.createRange();
    r.setStart(line1, 0);
    r.setEnd(line2, line2.childNodes.length);
    sel.select(r);
    fireEvent.click(screen.getByRole("button", { name: "Quote selection" }));
    expect(onQuote).toHaveBeenCalledWith({
      kind: "file",
      source_agent_id: agent,
      path: "src/app.py",
      text: "````python\nx = 1\ny = '```'\n````",
      line_range: "L1-L2",
    });
  });

  it("quotes sandboxed HTML preview selections only from the preview iframe window", async () => {
    const agent: AgentUuid = "0190a000-0000-7000-8000-000000000007";
    const onQuote = vi.fn();
    const view = renderWithBrowser(
      <WorkspaceFileView
        target={{ path: "reports/dashboard.html" }}
        agentId={agent}
        onQuote={onQuote}
        user={{
          scope: "agent:node:1",
          choose: vi.fn(),
          workspace: {
            list: vi.fn(), preview,
            content: vi.fn(() => Promise.resolve(response({
              path: "reports/dashboard.html", name: "dashboard.html", extension: ".html",
              content: "<h1>Dashboard</h1>", size: 18, binary: false,
            }))),
            url: vi.fn((target: string) => `/media?path=${target}`),
          },
        }}
      />,
      { wrapper: TestWrapper },
    );
    const frame = await screen.findByTestId("workspace-html");
    view.container.querySelector("section")!.getBoundingClientRect = () => ({
      x: 0, y: 0, left: 0, top: 0, right: 600, bottom: 500, width: 600, height: 500, toJSON: () => ({}),
    });
    frame.getBoundingClientRect = () => ({
      x: 0, y: 0, left: 0, top: 0, right: 600, bottom: 500, width: 600, height: 500, toJSON: () => ({}),
    });
    const postMessage = vi.fn();
    const ownWin = { postMessage } as unknown as Window;
    const spoofWin = { postMessage: vi.fn() } as unknown as Window;
    Object.defineProperty(frame, "contentWindow", { value: ownWin, configurable: true });
    const rect = { left: 20, top: 30, right: 120, bottom: 50, width: 100, height: 20 };

    act(() => {
      window.dispatchEvent(new MessageEvent("message", {
        source: spoofWin,
        data: { type: HTML_SELECTION_MESSAGE_TYPE, text: "spoofed", rect },
      }));
    });
    expect(screen.queryByTestId("quote-selection-popover")).toBeNull();

    act(() => {
      window.dispatchEvent(new MessageEvent("message", {
        source: ownWin,
        data: { type: HTML_SELECTION_MESSAGE_TYPE, text: "Revenue up 12%", rect },
      }));
    });
    fireEvent.click(screen.getByRole("button", { name: "Quote selection" }));
    expect(onQuote).toHaveBeenCalledWith({
      kind: "file",
      source_agent_id: agent,
      path: "reports/dashboard.html",
      text: "Revenue up 12%",
    });
    expect(postMessage).toHaveBeenCalledWith({ type: HTML_SELECTION_CLEAR_TYPE }, "*");
  });
});
