// Each selected context reads its latest token snapshot on activation.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";

import { apiWrapper, fakeApi } from "../transport/tests/api/fake-api";
import { useTokenUsage } from "./use-token-usage";
import type { TokenUsageResponse } from "../contracts/types";

// The hook subscribes to the shared per-agent SSE stream; a no-op is enough —
// this test covers the REST snapshot refresh, not SSE folding (covered by the
// timeline-store tests).
vi.mock("../transport/useEventStream", () => ({ useAgentEventStream: () => undefined }));

function tokenFixture(agentId: number): TokenUsageResponse {
  return {
    input_tokens: 1000 * agentId,
    output_tokens: 100,
    reasoning_tokens: 0,
    max_input_tokens: 200_000,
    soft_compact_tokens: 100_000,
    hard_compact_tokens: 150_000,
  };
}

interface TokenRead {
  agentId: number;
  signal: AbortSignal | undefined;
}

function wrapperFor(client: QueryClient, reads: TokenRead[], answer: (agentId: number) => Promise<TokenUsageResponse>) {
  const Gateway = apiWrapper(fakeApi({
    getTokenUsage: (agentId, signal) => {
      reads.push({ agentId, signal });
      return answer(agentId);
    },
  }));
  return ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>
      <Gateway>{children}</Gateway>
    </QueryClientProvider>
  );
}

afterEach(() => {
  cleanup();
});

describe("useTokenUsage agent switch", () => {
  it("serves a returned-to agent from cache and fires no read of its own", async () => {
    const reads: TokenRead[] = [];
    // Cold keys fetch regardless of a global staleTime default.
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false, staleTime: 5 * 60_000 } },
    });
    const wrapper = wrapperFor(qc, reads, (id) => Promise.resolve(tokenFixture(id)));
    const { result, rerender } = renderHook(
      ({ id }: { id: number | null }) => useTokenUsage(id, () => undefined),
      { initialProps: { id: 1 }, wrapper },
    );

    // Cold first visit: the observer fetches on its own.
    await waitFor(() => expect(reads).toHaveLength(1));
    expect(reads[0].agentId).toBe(1);
    expect(reads[0].signal).toBeInstanceOf(AbortSignal);

    // Switch to another agent (cold): fetches on its own.
    rerender({ id: 2 });
    await waitFor(() => expect(reads).toHaveLength(2));
    expect(reads[1].agentId).toBe(2);
    expect(reads[1].signal).toBeInstanceOf(AbortSignal);

    // Returning inside the retention window seeds from cache and fires no
    // read of its own (an earlier task batch 2) — the re-attach reconcile
    // (agent-reconcile.ts) is the one refresh.
    rerender({ id: 1 });
    await waitFor(() => expect(result.current.contextTokens).toBe(1000));
    expect(reads).toHaveLength(2);
  });

  it("reports contextPending until the cold key's first snapshot lands", async () => {
    const reads: TokenRead[] = [];
    let resolveUsage: (v: TokenUsageResponse) => void = () => undefined;
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = wrapperFor(
      qc,
      reads,
      () =>
        new Promise<TokenUsageResponse>((resolve) => {
          resolveUsage = resolve;
        }),
    );
    const initialProps: { id: number | null } = { id: 7 };
    const { result, rerender } = renderHook(
      ({ id }: { id: number | null }) => useTokenUsage(id, () => undefined),
      { initialProps, wrapper },
    );

    // Cold key: pending until the first snapshot lands.
    expect(result.current.contextPending).toBe(true);

    await waitFor(() => expect(reads).toHaveLength(1));
    resolveUsage(tokenFixture(7));
    await waitFor(() => expect(result.current.contextPending).toBe(false));
    expect(result.current.contextTokens).toBe(7000);

    // No active agent: nothing is loading, so never "pending".
    rerender({ id: null });
    expect(result.current.contextPending).toBe(false);
  });
});
