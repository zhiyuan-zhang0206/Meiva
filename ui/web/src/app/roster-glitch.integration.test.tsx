import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { ATTACHMENT_PART_BYTES } from "@/lib/contracts/constants-generated";
import { useStagedUploads } from "@/lib/state/staged-uploads";
import { useStore } from "@/lib/state/store";
import { createHostApi } from "@/lib/transport/host/api";
import type { LiveChatAgent } from "@/lib/transport/host/live-wire";
import { nodeBrowserOrigin, nodeSessionFetch } from "@/lib/transport/host/node-session-test-mock";
import { resetTransport } from "@/lib/transport/tests/fake-api";
import type { HttpTransport } from "@/lib/transport/transport";
import { ApiProvider } from "@/lib/transport/transport-context";
import { deferred } from "@/test-support/deferred";

import { HomePageRoot } from "./page";
import { fakeAgentList, isListPath } from "@/lib/transport/host/tests/agent-list";
import { LiveChat } from "./live-conversation";
import { cleanupHomePageTest, wrap } from "./page-test-mock";

// meiva:note
// The home page over the real host client: a list stream that drops must leave the sidebar, the
// open conversation and its in-flight upload standing; a Host that stops answering leaves the list
// with its conversations, and they come back with what was staged for them.
const REMOTE: LiveChatAgent = {
  agent: "0190a000-0000-7000-8000-000000009104", alias: "9104", node: "macbook-air",
  harness: "claude_code", capabilities: { stop: true, attachments: true },
};
const LOCAL: LiveChatAgent = {
  agent: "0190a000-0000-7000-8000-000000000305", alias: "305", node: "main-mini",
  harness: "claude_code", capabilities: { stop: true, attachments: true },
};
const CHUNK = ATTACHMENT_PART_BYTES;

type Roster = "healthy" | "failing" | "unanswered" | "removed" | "refused";

const SNAPSHOTS = {
  healthy: { agents: [REMOTE, LOCAL] },
  unanswered: { agents: [LOCAL], unavailable_hosts: [REMOTE.node] },
  removed: { agents: [LOCAL], releases: { [REMOTE.node]: "same" }, unavailable_hosts: ["office-mini"] },
};

/** The page's Host: what it says about the list can change while the page is open. */
function listHost() {
  let state: Roster = "healthy";
  const list = fakeAgentList(() => SNAPSHOTS[state === "failing" || state === "refused" ? "healthy" : state]);
  return {
    open(path: string, signal?: AbortSignal | null): Promise<Response> {
      if (state === "failing") return Promise.resolve(new Response(null, { status: 503 }));
      if (state === "refused") return Promise.resolve(new Response(null, { status: 403 }));
      return list.open(path, signal);
    },
    set roster(next: Roster) {
      state = next;
      if (next === "failing" || next === "refused") list.drop();
      else list.push();
    },
  };
}

async function openConversation(selected = REMOTE) {
  const host = listHost();
  const secondChunk = deferred<undefined>();
  const parts: { offset: number; signal: AbortSignal | null | undefined }[] = [];
  const fetch: HttpTransport["fetch"] = async (url, init) => {
    if (isListPath(url)) return host.open(url, init.signal);
    const path = url.replace(/[?&]host=[^&]*/, "");
    if (path.includes("/attachments/") && path.endsWith("/parts")) {
      const body = JSON.parse(typeof init.body === "string" ? init.body : "") as { offset: number; size: number };
      parts.push({ offset: body.offset, signal: init.signal });
      if (body.offset === CHUNK) await secondChunk.promise;
      return Response.json({ received: Math.min(body.offset + CHUNK, body.size) });
    }
    if (path.includes("/stream")) {
      return new Response(new ReadableStream<Uint8Array>({
        start(controller) {
          init.signal?.addEventListener("abort", () => controller.close(), { once: true });
        },
      }), { headers: { "content-type": "text/event-stream" } });
    }
    if (path.includes("/timeline")) {
      return Response.json({
        head_seq: "1", head_rev: "1", next_before_seq: null, next_after_seq: null, active_turn_id: null,
        run_status: "idle", server_now: "2026-12-21T00:00:00Z",
        items: [{
          seq: "1", rev: "1", item_id: "pub:1", kind: "assistant_message", status: "completed",
          show_timestamp: true, payload: "Earlier reply", body_state: "available",
          created_at: "2026-12-21T00:00:00Z", meta: {},
        }],
      });
    }
    if (path.endsWith("/questions")) return Response.json({ open: [] });
    if (path.endsWith("/steps")) return Response.json({ goal: null, steps: [], updated_at: null, max_visible_items: 6 });
    return new Response(null, { status: 404 });
  };
  const api = createHostApi({ fetch: nodeSessionFetch(fetch) }, vi.fn(), nodeBrowserOrigin);
  await api.login("fixture");
  useStore.getState().setActiveId(selected.agent);
  const view = wrap(
    <ApiProvider api={api}>
      <LiveChat client={api.liveChat} attachmentDigest={crypto.subtle}>
        <HomePageRoot bfcacheId="_b_glitch_" />
      </LiveChat>
    </ApiProvider>,
  );
  await screen.findByText("Earlier reply");
  return { ...view, host, parts, secondChunk };
}

async function poll(): Promise<void> {
  await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
}

const composerInput = () => screen.getByTestId<HTMLTextAreaElement>("composer-input");
const card = () => screen.queryByTestId("composer-attachment-card");
const sidebarAliases = () => ["9104", "305"].filter((alias) =>
  screen.queryByRole("button", { name: new RegExp(`^#${alias}\\b`) }) !== null);

async function startUpload(parts: readonly unknown[], through: "drop" | "button" = "drop"): Promise<void> {
  const file = new File([new Uint8Array(3 * CHUNK)], "screenshot.bin", { type: "application/octet-stream" });
  if (through === "drop") {
    fireEvent.drop(screen.getByTestId("composer"), { dataTransfer: { files: [file], types: ["Files"] } });
  } else {
    const picker = screen.getByTestId("composer").querySelector("input[type=file]");
    if (picker === null) throw new Error("The composer has no file picker.");
    fireEvent.change(picker, { target: { files: [file] } });
  }
  await waitFor(() => expect(parts).toHaveLength(2));
}

let previousActiveId: ReturnType<typeof useStore.getState>["activeId"];

beforeEach(() => {
  resetTransport();
  previousActiveId = useStore.getState().activeId;
  vi.useFakeTimers({ shouldAdvanceTime: true });
});

afterEach(() => {
  cleanupHomePageTest();
  vi.useRealTimers();
  useStagedUploads.getState().clear();
  useStore.getState().setActiveId(previousActiveId);
  window.sessionStorage.clear();
});

it("keeps the sidebar, the conversation and the in-flight upload while the list stream is down", async () => {
  const { host, parts, secondChunk } = await openConversation();
  await startUpload(parts);
  const input = composerInput();
  const reply = screen.getByText("Earlier reply");

  host.roster = "failing";
  await poll();
  expect(screen.getByText("Could not load live conversations.")).toBeTruthy();
  expect(sidebarAliases()).toEqual(["9104", "305"]);
  expect(composerInput()).toBe(input);
  expect(screen.getByText("Earlier reply")).toBe(reply);
  expect(parts[1].signal?.aborted).toBe(false);
  // The remaining chunks still pass the grant check while the stream is down.
  await act(async () => { secondChunk.resolve(undefined); await secondChunk.promise; });
  await waitFor(() => expect(card()?.dataset.status).toBe("ready"));
  expect(parts.map((part) => part.offset)).toEqual([0, CHUNK, 2 * CHUNK]);

  host.roster = "healthy";
  await poll();
  await poll();
  expect(screen.queryByText("Could not load live conversations.")).toBeNull();
  expect(screen.getByText("Earlier reply")).toBeTruthy();
  expect(card()?.dataset.status).toBe("ready");
});

it("removes an unreachable Host's rows and keeps what was staged for its Agents", async () => {
  const { host, parts, secondChunk } = await openConversation();
  await startUpload(parts);
  await act(async () => { secondChunk.resolve(undefined); await secondChunk.promise; });
  await waitFor(() => expect(card()?.dataset.status).toBe("ready"));

  host.roster = "unanswered";
  await poll();
  expect(sidebarAliases()).toEqual(["305"]);
  expect(screen.getByText("Earlier reply")).toBeTruthy();
  expect(screen.queryByTestId("timeline-notice")).toBeNull();

  host.roster = "healthy";
  await poll();
  expect(sidebarAliases()).toEqual(["9104", "305"]);
  await waitFor(() => expect(card()?.dataset.status).toBe("ready"));
});

it("keeps a live conversation clear of notices about another Host", async () => {
  const { host } = await openConversation(LOCAL);
  const reply = screen.getByText("Earlier reply");
  expect(composerInput().disabled).toBe(false);

  host.roster = "unanswered";
  await poll();
  expect(sidebarAliases()).toEqual(["305"]);
  expect(screen.getByText("Earlier reply")).toBe(reply);
  expect(composerInput().disabled).toBe(false);
  expect(screen.queryByTestId("timeline-notice")).toBeNull();
});

it("fails closed when the Agent's own Host answers without it", async () => {
  const { host, parts } = await openConversation();
  await startUpload(parts);

  host.roster = "removed";
  await poll();
  expect(await screen.findByText("This conversation is unavailable.")).toBeTruthy();
  expect(sidebarAliases()).toEqual(["305"]);
  expect(screen.queryByText("Earlier reply")).toBeNull();
  expect(composerInput().disabled).toBe(true);
  expect(card()).toBeNull();
  expect(parts[1].signal?.aborted).toBe(true);
  await waitFor(() => expect(useStagedUploads.getState().byAgent[REMOTE.agent]).toEqual([]));
});

it("fails closed when the Agent list is refused", async () => {
  const { host, parts } = await openConversation();
  await startUpload(parts);

  host.roster = "refused";
  await poll();
  expect(sidebarAliases()).toEqual([]);
  expect(screen.queryByText("Earlier reply")).toBeNull();
  expect(composerInput().disabled).toBe(true);
  expect(card()).toBeNull();
  expect(parts[1].signal?.aborted).toBe(true);
  expect(useStagedUploads.getState().byAgent).toEqual({});
});

it("keeps each conversation's attachments across switching between them", async () => {
  const { parts, secondChunk } = await openConversation();
  await startUpload(parts, "button");

  act(() => useStore.getState().setActiveId(LOCAL.agent));
  await waitFor(() => expect(card()).toBeNull());
  await act(async () => { secondChunk.resolve(undefined); await secondChunk.promise; });

  act(() => useStore.getState().setActiveId(REMOTE.agent));
  await waitFor(() => expect(card()?.dataset.status).toBe("ready"));
  expect(screen.getAllByTestId("composer-attachment-card")).toHaveLength(1);
  expect(parts).toHaveLength(3);
});
