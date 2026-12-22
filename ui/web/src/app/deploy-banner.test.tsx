import { act, cleanup, fireEvent, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { createLazyChunk } from "@/components/content/lazy-chunk";
import { Composer } from "@/components/conversation/composer";
import { DeployBanner } from "@/components/shell/deploy-banner";
import { watchNextAssetFailures } from "@/lib/browser/system-browser";
import { fakeBrowser } from "@/lib/browser/testing";
import type { AgentUuid } from "@/lib/contracts/types";
import { useStagedUploads } from "@/lib/state/staged-uploads";
import {
  createDeployState,
  DEPLOY_RELOAD_KEY_PREFIX,
  DeployStateContext,
  RELEASE_HEADER,
} from "@/lib/transport/deploy-state";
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
    headers: path.endsWith("/legacy")
      ? {}
      : {
          [RELEASE_HEADER]: path.endsWith("/first")
            ? "rel-first"
            : path.endsWith("/third")
              ? "rel-third"
              : "rel-second",
        },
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
    browser,
    state,
    reload,
    gateway: async (release: "first" | "second" | "third" | "legacy") => {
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
  useStagedUploads.getState().clear();
  vi.useRealTimers();
});

it("leaves an unavailable gateway to the individual request", async () => {
  const { state } = mount();
  const http = state.observe({ fetch: () => Promise.resolve(new Response(null, { status: 503 })) });
  await expect(http.fetch("/api/agents", {})).resolves.toMatchObject({ status: 503 });
  expect(screen.queryByRole("status")).toBeNull();
});

it("auto-reloads on a clean idle page and records the target release", async () => {
  const { browser, gateway, reload } = mount();
  await gateway("second");
  expect(reload).toHaveBeenCalledOnce();
  expect(browser.sessionValues.get(`${DEPLOY_RELOAD_KEY_PREFIX}rel-second`)).toBe("1");
});

it("falls back to the manual banner when the reload guard already ran for that release", async () => {
  const browser = fakeBrowser({ session: { [`${DEPLOY_RELOAD_KEY_PREFIX}rel-second`]: "1" } });
  const { gateway, reload } = mount({ browser });
  await gateway("second");
  await advance(10_000);
  expect(reload).not.toHaveBeenCalled();
  const refresh = screen.getByRole<HTMLButtonElement>("button", { name: "Refresh" });
  expect(refresh.disabled).toBe(false);
  fireEvent.click(refresh);
  expect(reload).toHaveBeenCalledOnce();
});

it("auto-reloads once for a newer distinct release after a previous release guard tripped", async () => {
  const browser = fakeBrowser({ session: { [`${DEPLOY_RELOAD_KEY_PREFIX}rel-second`]: "1" } });
  const { gateway, reload } = mount({ browser });
  await gateway("second");
  expect(reload).not.toHaveBeenCalled();

  await gateway("third");
  expect(reload).toHaveBeenCalledOnce();
  expect(browser.sessionValues.get(`${DEPLOY_RELOAD_KEY_PREFIX}rel-third`)).toBe("1");
});

it("falls back to the manual banner when session storage is unavailable", async () => {
  const browser = fakeBrowser({ session: {} });
  browser.refuseStorage(true);
  const { gateway, reload } = mount({ browser });
  await gateway("second");
  await advance(10_000);
  expect(reload).not.toHaveBeenCalled();
  const refresh = screen.getByRole<HTMLButtonElement>("button", { name: "Refresh" });
  expect(refresh.disabled).toBe(false);
  fireEvent.click(refresh);
  expect(reload).toHaveBeenCalledOnce();
});

it("auto-reloads with a saved text draft when unfocused and restores the composer text", async () => {
  const browser = fakeBrowser({ session: {} });
  const view = mount({ browser, draft: true });
  fireEvent.change(screen.getByRole("textbox"), { target: { value: "Unsent text" } });
  await view.gateway("second");
  expect(view.reload).toHaveBeenCalledOnce();

  view.unmount();
  mount({ browser, draft: true });
  expect(screen.getByRole<HTMLTextAreaElement>("textbox").value).toBe("Unsent text");
});

it("waits while the composer is focused and auto-reloads on safe blur", async () => {
  const browser = fakeBrowser({ session: {} });
  const { gateway, reload } = mount({ browser, draft: true });
  const textbox = screen.getByRole<HTMLTextAreaElement>("textbox");
  act(() => { textbox.focus(); });
  fireEvent.change(textbox, { target: { value: "Typing now" } });
  await gateway("second");
  await advance(10_000);
  expect(reload).not.toHaveBeenCalled();
  expect(screen.getByRole("status").textContent).toBe("A new version is available. Refresh to load it.");
  expect(browser.sessionValues.has(`${DEPLOY_RELOAD_KEY_PREFIX}rel-second`)).toBe(false);

  act(() => { textbox.blur(); });
  await advance(0);
  expect(reload).toHaveBeenCalledOnce();
  expect(browser.sessionValues.get(`${DEPLOY_RELOAD_KEY_PREFIX}rel-second`)).toBe("1");
});

it("waits while focus moves between editable elements and reloads only after leaving them", async () => {
  const browser = fakeBrowser({ session: {} });
  const { gateway, reload } = mount({ browser });
  const input = document.createElement("input");
  input.type = "text";
  const editable = document.createElement("div");
  editable.setAttribute("contenteditable", "true");
  editable.tabIndex = 0;
  document.body.append(input, editable);
  try {
    act(() => { input.focus(); });
    await gateway("second");
    expect(reload).not.toHaveBeenCalled();

    act(() => { editable.focus(); });
    await advance(100);
    expect(reload).not.toHaveBeenCalled();

    act(() => { editable.blur(); });
    await advance(0);
    expect(reload).toHaveBeenCalledOnce();
  } finally {
    input.remove();
    editable.remove();
  }
});

it("waits until IME composition ends before auto-reloading", async () => {
  const browser = fakeBrowser({ session: {} });
  const { gateway, reload } = mount({ browser, draft: true });
  const textbox = screen.getByRole<HTMLTextAreaElement>("textbox");
  act(() => { textbox.focus(); });
  await gateway("second");
  expect(reload).not.toHaveBeenCalled();

  fireEvent.compositionStart(textbox);
  act(() => { textbox.blur(); });
  await advance(100);
  expect(reload).not.toHaveBeenCalled();

  fireEvent.compositionEnd(textbox);
  await advance(0);
  expect(reload).toHaveBeenCalledOnce();
});

it("protects a file-only draft during upload and after staging", async () => {
  const upload = Promise.withResolvers<Awaited<ReturnType<HostAttachmentUpload["stage"]>>>();
  const discard = vi.fn(() => Promise.resolve());
  const { browser, gateway, reload } = mount({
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
  expect(reload).not.toHaveBeenCalled();
  expect(browser.sessionValues.has(`${DEPLOY_RELOAD_KEY_PREFIX}rel-second`)).toBe(false);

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
  expect(reload).toHaveBeenCalledOnce();
  expect(browser.sessionValues.get(`${DEPLOY_RELOAD_KEY_PREFIX}rel-second`)).toBe("1");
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

it("handles a failed Next.js asset without waiting for a changed API header and guards loops", () => {
  const browser = fakeBrowser({ session: {} });
  const first = mount({ browser });
  const unwatchFirst = watchNextAssetFailures(first.state.failedAsset);
  const script = document.createElement("script");
  script.type = "application/json";
  document.body.appendChild(script);
  try {
    script.src = "/unrelated.js";
    act(() => { script.dispatchEvent(new Event("error", { bubbles: true })); });
    expect(screen.queryByRole("status")).toBeNull();
    expect(first.reload).not.toHaveBeenCalled();

    script.src = "/_next/static/chunks/stale.js";
    act(() => { script.dispatchEvent(new Event("error", { bubbles: true })); });
    expect(first.reload).toHaveBeenCalledOnce();
    expect(browser.sessionValues.get(`${DEPLOY_RELOAD_KEY_PREFIX}asset:rel-first`)).toBe("1");
  } finally {
    unwatchFirst();
    first.unmount();
  }

  const second = mount({ browser });
  const unwatchSecond = watchNextAssetFailures(second.state.failedAsset);
  try {
    script.src = "/_next/static/chunks/stale.js";
    act(() => { script.dispatchEvent(new Event("error", { bubbles: true })); });
    expect(screen.getByRole("status").textContent).toBe("A new version is available. Refresh to load it.");
    expect(second.reload).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    expect(second.reload).toHaveBeenCalledOnce();
  } finally {
    unwatchSecond();
    script.remove();
  }
});

it("handles a failed dynamic import for a Next.js asset", async () => {
  const browser = fakeBrowser({ session: { [`${DEPLOY_RELOAD_KEY_PREFIX}asset:rel-first`]: "1" } });
  const { state, reload } = mount({ browser });
  const unwatch = watchNextAssetFailures(state.failedAsset);
  try {
    const reason = new TypeError(`Failed to fetch dynamically imported module: ${location.origin}/_next/static/old.js`);
    const chunk = createLazyChunk({ name: "test", importModule: () => Promise.reject(reason), report: vi.fn() });
    await act(async () => {
      await expect(chunk.load()).rejects.toThrow(reason);
    });
    expect(reload).not.toHaveBeenCalled();
    expect(screen.getByRole("status").textContent).toBe("A new version is available. Refresh to load it.");
  } finally {
    unwatch();
  }
});
