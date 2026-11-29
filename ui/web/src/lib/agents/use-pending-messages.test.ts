import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ComponentProps, ReactNode } from "react";
import { createElement } from "react";
import { describe, expect, it, vi } from "vitest";

import type { PendingInbound } from "../contracts/types";
import { ApiProvider, StreamHubProvider } from "../transport/transport-context";
import { AgentEventStreamProvider, SseRuntimeContext, type SseRuntime } from "../transport/useEventStream";
import type { Api } from "../transport/api";
import { usePendingMessagesState, withoutTimelineDuplicates } from "./use-pending-messages";

function pending(over: Partial<PendingInbound> & { id: number }): PendingInbound {
  return {
    source: "user",
    sender: "user",
    content: "hello",
    images: null,
    created_at: "2026-09-16T00:00:00Z",
    ...over,
  };
}

// meiva:note
// Task #3683: an external-harness chat stays in the pending list until the provider
// confirms it, so the strip must not show a message the timeline already renders.
describe("withoutTimelineDuplicates", () => {
  it("drops a pending inbound already rendered in the timeline", () => {
    const out = withoutTimelineDuplicates(
      [pending({ id: 206838, content: "captured by the takeover" }), pending({ id: 206900, content: "still queued" })],
      [{ inbound_id: 206838 }],
    );
    expect(out.map((p) => p.id)).toEqual([206900]);
  });

  it("keeps everything when no timeline item carries an inbound id", () => {
    const out = withoutTimelineDuplicates([pending({ id: 7 })], [{ inbound_id: null }, { inbound_id: null }]);
    expect(out.map((p) => p.id)).toEqual([7]);
  });

  it("handles empty inputs on either side", () => {
    expect(withoutTimelineDuplicates([], [{ inbound_id: 7 }])).toEqual([]);
    expect(withoutTimelineDuplicates([pending({ id: 7 })], []).map((p) => p.id)).toEqual([7]);
  });

  it("preserves the oldest-first order of the remaining queue", () => {
    const out = withoutTimelineDuplicates(
      [pending({ id: 1 }), pending({ id: 2 }), pending({ id: 3 })],
      [{ inbound_id: 2 }],
    );
    expect(out.map((p) => p.id)).toEqual([1, 3]);
  });
});

describe("usePendingMessagesState monotonic revision", () => {
  it("ignores aborted getPendingMessages resolves without advancing updateCount or poisoning expectedDataCount", async () => {
    let resolveAborted!: (rows: PendingInbound[]) => void;
    let firstSignal: AbortSignal | undefined;
    const getPendingMessages = vi.fn((_agentId: number, signal?: AbortSignal) => {
      if (!firstSignal) {
        firstSignal = signal;
        return new Promise<PendingInbound[]>((resolve) => { resolveAborted = resolve; });
      }
      return Promise.resolve([]);
    });
    const api = { getPendingMessages } as unknown as Api;
    const hub = {
      open: () => vi.fn(),
      probe: () => Promise.resolve(true),
      subscribe: () => vi.fn(),
      subscribeConnection: () => vi.fn(),
      getState: () => "open" as const,
    } as unknown as ComponentProps<typeof StreamHubProvider>["hub"];
    const runtime: SseRuntime = {
      authStatus: "unauthenticated",
      isVisible: true,
      activeId: 55,
      reconnectNonce: 0,
      bumpReconnect: vi.fn(),
      mergedChannels: [],
    };
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrap = ({ children }: { children: ReactNode }) =>
      createElement(
        QueryClientProvider,
        { client: queryClient },
        createElement(
          ApiProvider,
          {
            api,
            children: createElement(
              StreamHubProvider,
              {
                hub,
                children: createElement(
                  SseRuntimeContext.Provider,
                  {
                    value: runtime,
                    children: createElement(AgentEventStreamProvider, { children }),
                  },
                ),
              },
            ),
          },
        ),
      );

    const { result } = renderHook(() => usePendingMessagesState(55, vi.fn()), { wrapper: wrap });
    await waitFor(() => expect(getPendingMessages).toHaveBeenCalledTimes(1));

    await act(async () => {
      await queryClient.cancelQueries({ queryKey: ["pending", 55] });
    });
    expect(firstSignal?.aborted).toBe(true);
    const beforeMark = result.current.readUpdateCount(55);

    await act(async () => {
      resolveAborted([]);
      await Promise.resolve();
    });
    expect(result.current.updateCount).toBe(0);
    expect(result.current.updateCount).toBeLessThanOrEqual(beforeMark);

    act(() => {
      queryClient.setQueryData(["pending", 55], []);
    });
    await waitFor(() => expect(result.current.updateCount).toBeGreaterThan(beforeMark));
    queryClient.clear();
  });
});
