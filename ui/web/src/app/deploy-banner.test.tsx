import { act, cleanup, fireEvent, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { createLazyChunk } from "@/components/content/lazy-chunk";
import { Composer } from "@/components/conversation/composer";
import { DeployBanner } from "@/components/shell/deploy-banner";
import { watchNextAssetFailures } from "@/lib/browser/system-browser";
import { fakeBrowser } from "@/lib/browser/testing";
import type { AgentUuid } from "@/lib/contracts/types";
import { createDeployState, DeployStateContext, RELEASE_HEADER } from "@/lib/transport/deploy-state";
import type { HostAttachmentUpload } from "@/lib/transport/host/live";
import { renderWithProviders } from "@/test-support/render";

const agent = "0190a000-0000-7000-8000-00000000f00d" as AgentUuid;

function mount({
  browser = fakeBrowser({ session: {} }),
  draft = false,
  hostUploads,
}: {
  browser?: ReturnType<typeof fakeBrowser>;
  draft?: boolean;
  hostUploads?: HostAttachmentUpload;
} = {}) {
  const state = createDeployState("rel-first");
  const reload = vi.fn();
  const http = state.observe({ fetch: (path) => Promise.resolve(new Response(null, {
    headers: path.endsWith("/legacy") ? {} : { [RELEASE_HEADER]: path.endsWith("/first") ? "rel-first" : "rel-second" },
  })) });
  const view = renderWithProviders(
    <DeployStateContext.Provider value={state}>
      <DeployBanner state={state} reload={reload} />
      {draft && <Composer
        mode="idle"
        draftAddress={agent}
        hostUploads={hostUploads}
        diagnostics={{ error: vi.fn(), warn: vi.fn() }}
        onSend={vi.fn(() => Promise.resolve(true))}
        onStop={vi.fn()}
      />}
    </DeployStateContext.Provider>,
    { browser },
  );
  return {
    ...view,
    state,
    reload,
    gateway: async (release: "first" | "second" | "legacy") => {
      await act(async () => { await http.fetch(`/api/${release}`, {}); });
    },
  };
}

const advance = async (ms: number) => {
  await act(async () => { await vi.advanceTimersByTimeAsync(ms); });
};

beforeEach(() => vi.useFakeTimers());
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

it("leaves an unavailable gateway to the individual request", async () => {
  const { state } = mount();
  const http = state.observe({ fetch: () => Promise.resolve(new Response(null, { status: 503 })) });
  await expect(http.fetch("/api/agents", {})).resolves.toMatchObject({ status: 503 });
  expect(screen.queryByRole("status")).toBeNull();
});

it("offers refresh on a different release and reloads only on click", async () => {
  const { gateway, reload } = mount();
  await gateway("second");
  const refresh = screen.getByRole("button", { name: "Refresh" });
  await advance(10_000);
  expect(reload).not.toHaveBeenCalled();
  fireEvent.click(refresh);
  expect(reload).toHaveBeenCalledOnce();
});

it("refreshes only on click with a draft and restores the composer text", async () => {
  const browser = fakeBrowser({ session: {} });
  const view = mount({ browser, draft: true });
  fireEvent.change(screen.getByRole("textbox"), { target: { value: "Unsent text" } });
  await view.gateway("second");
  await advance(4_000);
  expect(view.reload).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
  await advance(1);
  expect(view.reload).toHaveBeenCalledOnce();

  view.unmount();
  mount({ browser, draft: true });
  expect(screen.getByRole<HTMLInputElement>("textbox").value).toBe("Unsent text");
});

it("protects a file-only draft during upload and after staging", async () => {
  const upload = Promise.withResolvers<Awaited<ReturnType<HostAttachmentUpload["stage"]>>>();
  const discard = vi.fn(() => Promise.resolve());
  const { gateway, reload } = mount({
    draft: true, hostUploads: { stage: () => upload.promise, discard },
  });
  fireEvent.drop(screen.getByTestId("composer"), {
    dataTransfer: { files: [new File(["draft"], "draft.txt", { type: "text/plain" })] },
  });
  expect(screen.getByRole<HTMLTextAreaElement>("textbox").value).toBe("");
  expect(screen.getByTestId("composer-attachment-card").dataset.status).toBe("uploading");
  await gateway("second");
  await advance(1_000);
  expect(screen.getByRole("status").textContent).toContain("Send or remove the unsent attachments");
  const refresh = screen.getByRole<HTMLButtonElement>("button", { name: "Refresh" });
  expect(refresh.disabled).toBe(true);

  await act(async () => {
    upload.resolve({ file_id: "f".repeat(32), name: "draft.txt", size: 5, content_type: "text/plain" });
    await upload.promise;
  });
  expect(screen.getByTestId("composer-attachment-card").dataset.status).toBe("ready");
  fireEvent.click(refresh);
  await advance(1_000);
  expect(reload).not.toHaveBeenCalled();
  expect(discard).not.toHaveBeenCalled();

  fireEvent.click(screen.getByRole("button", { name: /Remove draft.txt/i }));
  expect(refresh.disabled).toBe(false);
  fireEvent.click(refresh);
  expect(reload).toHaveBeenCalledOnce();
});

it("blocks Refresh when the composer draft write fails", async () => {
  const backing = fakeBrowser({ session: {} });
  const browser = {
    ...backing,
    session: {
      ...backing.session,
      write: (key: string, value: string) => key.startsWith("composer-draft-")
        ? "unavailable" as const : backing.session.write(key, value),
    },
  };
  const { gateway, reload } = mount({ browser, draft: true });
  const textbox = screen.getByRole<HTMLTextAreaElement>("textbox");
  fireEvent.change(textbox, { target: { value: "Only in memory" } });
  await gateway("second");
  expect(screen.getByRole("status").textContent).toContain("Could not save your text draft");
  const refresh = screen.getByRole<HTMLButtonElement>("button", { name: "Refresh" });
  expect(refresh.disabled).toBe(true);
  fireEvent.click(refresh);
  await advance(1_000);
  expect(reload).not.toHaveBeenCalled();
  expect(textbox.value).toBe("Only in memory");
  fireEvent.change(textbox, { target: { value: "" } });
});

it("handles a failed Next.js asset without waiting for a changed API header", () => {
  const { state, reload } = mount();
  const unwatch = watchNextAssetFailures(state.failedAsset);
  const script = document.createElement("script");
  script.type = "application/json";
  document.body.appendChild(script);
  try {
    script.src = "/unrelated.js";
    act(() => { script.dispatchEvent(new Event("error", { bubbles: true })); });
    expect(screen.queryByRole("status")).toBeNull();

    script.src = "/_next/static/chunks/stale.js";
    act(() => { script.dispatchEvent(new Event("error", { bubbles: true })); });
    expect(screen.getByRole("status").textContent).toBe("A new version is available. Refresh to load it.");
    expect(reload).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    expect(reload).toHaveBeenCalledOnce();
  } finally {
    unwatch();
    script.remove();
  }
});

it("handles a failed dynamic import for a Next.js asset", async () => {
  const { state } = mount();
  const unwatch = watchNextAssetFailures(state.failedAsset);
  try {
    const reason = new TypeError(`Failed to fetch dynamically imported module: ${location.origin}/_next/static/old.js`);
    const chunk = createLazyChunk({ name: "test", importModule: () => Promise.reject(reason), report: vi.fn() });
    await act(async () => {
      await expect(chunk.load()).rejects.toThrow(reason);
    });
    expect(screen.getByRole("status").textContent).toBe("A new version is available. Refresh to load it.");
  } finally {
    unwatch();
  }
});
