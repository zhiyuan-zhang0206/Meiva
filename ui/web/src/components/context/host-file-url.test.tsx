import { cleanup, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";

import { fakeBrowser } from "@/lib/browser/testing";
import { useHostFileUrl, useSvgImageUrl } from "@/lib/context/host-file-url";
import { renderWithBrowser } from "@/test-support/render";

function Observer({ read, wanted }: { read: (signal: AbortSignal) => Promise<Blob>; wanted: boolean }) {
  const { url, error } = useHostFileUrl("agent", "file", read, wanted);
  return <output data-testid={wanted ? "wanted" : "idle"}>{error?.message ?? url ?? ""}</output>;
}

function SvgObserver({ target }: { target: string }) {
  const { url, error } = useSvgImageUrl(target, true);
  return <output data-testid="svg">{error?.message ?? url ?? ""}</output>;
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

// A read that stays in flight until the test ends it, and the signals it was given.
function heldRead() {
  const signals: AbortSignal[] = [];
  let finish: (blob: Blob) => void = () => undefined;
  const read = vi.fn((signal: AbortSignal) => {
    signals.push(signal);
    return new Promise<Blob>((resolve) => { finish = resolve; });
  });
  return { read, signals, finish: () => finish(new Blob(["bytes"])) };
}

function observers(client: QueryClient, read: (signal: AbortSignal) => Promise<Blob>, keys: readonly string[]) {
  return (
    <QueryClientProvider client={client}>
      {keys.map((key) => <Observer key={key} read={read} wanted />)}
    </QueryClientProvider>
  );
}

const nextTask = () => new Promise((resolve) => setTimeout(resolve, 0));

describe("useHostFileUrl", () => {
  // Two observers share one query; a refetch runs whichever observer's reader was set last.
  it("refetches with the reader while another observer of the same file is not asking", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const read = vi.fn(() => Promise.resolve(new Blob(["bytes"])));
    const observers = () => (
      <QueryClientProvider client={client}>
        <Observer read={read} wanted />
        <Observer read={read} wanted={false} />
      </QueryClientProvider>
    );
    const view = renderWithBrowser(observers());
    await vi.waitFor(() => expect(screen.getByTestId("wanted").textContent).toMatch(/^blob:/));

    // The idle observer renders last, as the path bar's clock made it do.
    view.rerender(observers());
    await client.invalidateQueries({ queryKey: ["host-file", "agent"] });

    expect(read).toHaveBeenCalledTimes(2);
    expect(screen.getByTestId("wanted").textContent).toMatch(/^blob:/);
  });

  // A sent message leaves the pending queue and appears in the timeline in one commit.
  it("hands an in-flight read to the observer that replaces the one that unmounted", async () => {
    const client = new QueryClient();
    const { read, signals, finish } = heldRead();
    const view = renderWithBrowser(observers(client, read, ["pending"]));

    view.rerender(observers(client, read, ["row"]));
    await nextTask();
    finish();

    await vi.waitFor(() => expect(screen.getByTestId("wanted").textContent).toMatch(/^blob:/));
    expect(read).toHaveBeenCalledTimes(1);
    expect(signals[0].aborted).toBe(false);
  });

  it("aborts an in-flight read only when its last observer is gone", async () => {
    const client = new QueryClient();
    const { read, signals } = heldRead();
    const view = renderWithBrowser(observers(client, read, ["pending", "row"]));

    view.rerender(observers(client, read, ["row"]));
    await nextTask();
    expect(signals[0].aborted).toBe(false);

    view.rerender(observers(client, read, []));
    await vi.waitFor(() => expect(signals[0].aborted).toBe(true));
    expect(read).toHaveBeenCalledTimes(1);
  });

  it("keeps SVG image blobs isolated from raw download/attachment blobs", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const browser = fakeBrowser();
    const created: Blob[] = [];
    const createSpy = browser.objectUrls.create.bind(browser.objectUrls);
    browser.objectUrls.create = (blob) => {
      created.push(blob);
      return createSpy(blob);
    };
    const svgText = '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"></svg>';
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        Promise.resolve(
          new Response(new Blob([svgText], { type: "application/octet-stream" }), {
            status: 200,
            headers: { "Content-Type": "application/octet-stream" },
          }),
        ),
      ),
    );
    const rawRead = vi.fn(() => Promise.resolve(new Blob([svgText], { type: "application/octet-stream" })));

    renderWithBrowser(
      <QueryClientProvider client={client}>
        <Observer read={rawRead} wanted />
        <SvgObserver target="file" />
      </QueryClientProvider>,
      { browser },
    );

    await vi.waitFor(() => {
      expect(screen.getByTestId("wanted").textContent).toMatch(/^blob:/);
      expect(screen.getByTestId("svg").textContent).toMatch(/^blob:/);
    });
    expect(screen.getByTestId("wanted").textContent).not.toBe(screen.getByTestId("svg").textContent);
    expect(created.map((blob) => blob.type).sort()).toEqual(["application/octet-stream", "image/svg+xml"]);
  });
});
