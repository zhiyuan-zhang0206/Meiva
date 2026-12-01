// meiva:note
// useQuestions hook tests — the unresolved-questions data contract. GET
// /api/questions/open?agent_id= carries one agent's whole open set. Locks the invalidation
// policy: question_asked and question_resolved refetch the query, a reconnect refetches
// the fold-owned snapshot, and a failed fetch surfaces instead of reading as "no
// questions". The policy lives in the FOLD (lib/fold/questions) inside the real
// EventStreamProvider — these tests drive the fold through a stubbed EventSource,
// exactly like use-agents.test.ts.

// meiva:note
// @vitest-environment happy-dom

import { cleanup, renderHook, waitFor } from "@testing-library/react";
import { QueryClient } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { QuestionItem } from "../contracts/types";
import { realNetwork, startGateway, type TestGateway } from "../transport/tests/api/api-provider";
import { gatewayRig } from "../transport/tests/api/api-provider";
import { eventStreamHarness, type EventStreamHarness } from "../transport/tests/stream/event-stream-harness";
import {
  invalidateOpenQuestions,
  useQuestions,
} from "./use-questions";

function question(id: number, title: string): QuestionItem {
  return {
    id,
    agent_id: 1,
    agent_label: null,
    title,
    content: null,
    question: { type: "text" },
    created_at: "2026-06-14T00:00:00Z",
  };
}

let desk: { awaiting: QuestionItem[] };
let failureStatus: number | null;
let gateway: TestGateway;

let queryClient: QueryClient;
let stream: EventStreamHarness;

beforeEach(async () => {
  desk = { awaiting: [] };
  failureStatus = null;
  gateway = await startGateway(realNetwork.createServer, (request) => {
    const url = new URL(request.path, "http://gateway");
    if (url.pathname !== "/api/questions/open" || url.searchParams.get("agent_id") !== "1") return { kind: "text", status: 404, body: "unexpected route" };
    if (failureStatus !== null) return { kind: "text", status: failureStatus, body: "unavailable" };
    return { kind: "json", body: desk.awaiting };
  });
  queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  stream = eventStreamHarness({ api: gatewayRig(gateway).api, queryClient, wallNow: () => Date.now() });
});
afterEach(async () => {
  cleanup();
  vi.useRealTimers();
  await gateway.close();
});

function ids(items: readonly QuestionItem[]): number[] {
  return items.map((n) => n.id);
}

describe("useQuestions", () => {
  it("fetches the unresolved questions on mount", async () => {
    desk.awaiting = [question(2, "decision")];
    const { result } = renderHook(() => useQuestions(1), { wrapper: stream.wrapper });
    await waitFor(() => expect(ids(result.current.awaiting)).toEqual([2]));
  });

  it("question_resolved refetches the questions", async () => {
    desk.awaiting = [question(7, "q")];
    const { result } = renderHook(() => useQuestions(1), { wrapper: stream.wrapper });
    await waitFor(() => expect(ids(result.current.awaiting)).toEqual([7]));
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    await stream.whenSourceExists();

    desk.awaiting = [];
    stream.deliver({ role: "question_resolved", agent_id: 1, question_id: 7 });

    await waitFor(() => expect(ids(result.current.awaiting)).toEqual([]));
  });

  it("question_asked refetches the questions", async () => {
    const { result } = renderHook(() => useQuestions(1), { wrapper: stream.wrapper });
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    await stream.whenSourceExists();

    desk.awaiting = [question(8, "q")];
    stream.deliver({ role: "question_asked", agent_id: 1, question_id: 8, title: "q" });

    await waitFor(() => expect(ids(result.current.awaiting)).toEqual([8]));
  });

  it("reconnect (open) refetches the questions missed while disconnected", async () => {
    const { result } = renderHook(() => useQuestions(1), { wrapper: stream.wrapper });
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    await stream.whenSourceExists();

    desk.awaiting = [question(1, "missed question")];
    stream.open();

    await waitFor(() => expect(ids(result.current.awaiting)).toEqual([1]));
  });

  // meiva:note
  // Audit C3: failures must surface (stale-while-error), not silently degrade
  // to an empty list — the view cannot distinguish "empty" from "broken".
  it("a failed fetch surfaces error=true with an empty list", async () => {
    failureStatus = 503;
    const { result } = renderHook(() => useQuestions(1), { wrapper: stream.wrapper });
    await waitFor(() => expect(result.current.error).toBe(true));
    expect(result.current.awaiting).toEqual([]);
  });
});

describe("invalidateOpenQuestions", () => {
  it("refetches authoritative server open questions after a resolved submit", async () => {
    desk.awaiting = [question(1, "first"), question(2, "second")];
    const { result } = renderHook(() => useQuestions(1), { wrapper: stream.wrapper });
    await waitFor(() => expect(ids(result.current.awaiting)).toEqual([1, 2]));

    desk.awaiting = [question(2, "second")];
    await invalidateOpenQuestions(queryClient);

    await waitFor(() => expect(ids(result.current.awaiting)).toEqual([2]));
  });
});
