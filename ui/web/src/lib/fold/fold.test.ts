// meiva:note
// R4 layer 1 — fold unit tests (Task #1024). The pure reducers + the
// applyEvent dispatch: every snapshot×stream reconciliation rule lives here
// and is locked at the reducer level (the hook-level behavior is covered by
// use-agents / use-questions tests, which now
// drive the real fold through a stubbed EventSource).

import { describe, expect, it, vi } from "vitest";

import { inspectLiveQueryKey, type AgentRow, type SystemEvent } from "../contracts/types";
import { AGENTS_QUERY_KEY, foldAgents, AGENT_DIRECTORY_QUERY_KEY, AGENT_DETAIL_QUERY_KEY } from "./agents";
import { foldFleetGraph } from "./graph";
import { foldAgainstCache, applyEvent } from "./index";
import { foldQuestions, QUESTIONS_QUERY_KEY } from "./questions";
import { FLEET_GRAPH_KEY_PREFIX } from "./graph";

const baseAgent: AgentRow = {
  agent_id: 1,
  label: "a",
  status: "running",
  last_active_at: "2026-05-10T00:00:00Z", last_inbound_at: "2026-05-10T00:00:00Z",
  spawner: "user",
  harness: "meiva",
  capabilities: {
    can_fork: true, can_compact: true, can_attach: true,
    can_restart_while_running: true, has_context_meter: true, has_run_timeline: true,
  },
  fork_source_agent_id: null,
  spawned_at: "2026-05-10T00:00:00Z",
  machine: "test",
  supports_vision: true,
  llm_model: null, reasoning_effort: null,
    has_pending_question: false,
  has_unread_user_messages: false,
  liveness_state: "online",
};

describe("foldAgents", () => {
  it("treats lifecycle state as a hint for authoritative reads", () => {
    const event = { role: "agent_updated", agent_id: 1, snapshot: baseAgent } as unknown as SystemEvent;
    expect(foldAgents(event)).toEqual({ writes: [], invalidations: [
      { key: AGENTS_QUERY_KEY }, { key: AGENT_DIRECTORY_QUERY_KEY }, { key: [...AGENT_DETAIL_QUERY_KEY, 1] },
      { key: inspectLiveQueryKey(1) },
    ] });
  });
  it.each(["question_asked", "question_resolved"] as const)("%s repairs scalar attention without a lifecycle hint", (role) => {
    const event = { role, agent_id: 1, question_id: 7, title: "FYI" } as SystemEvent;
    const ctx = { getQueryData: () => undefined, setQueryData: vi.fn(), invalidateQueries: vi.fn() };
    applyEvent(ctx, event);
    expect(ctx.invalidateQueries).toHaveBeenCalledWith(AGENTS_QUERY_KEY);
    expect(ctx.invalidateQueries).toHaveBeenCalledWith(AGENT_DIRECTORY_QUERY_KEY);
    expect(ctx.invalidateQueries).toHaveBeenCalledWith([...AGENT_DETAIL_QUERY_KEY, 1]);
  });
  it("cannot accumulate hidden snapshots over an arbitrarily long session", () => {
    const state = { agents: [baseAgent], ancestors: [] };
    const writes = vi.fn();
    const ctx = { getQueryData: () => state, setQueryData: writes, invalidateQueries: vi.fn() };
    for (let id = 2; id <= 10001; id++) {
      applyEvent(ctx, { role: "agent_updated", agent_id: id, snapshot: { ...baseAgent, agent_id: id, status: "idling", display_to_user: false } } as unknown as SystemEvent);
    }
    expect(writes).not.toHaveBeenCalled();
    expect(state).toEqual({ agents: [baseAgent], ancestors: [] });
  });
});

describe("invalidation policies", () => {
  it("question_asked invalidates only the questions query", () => {
    const o = foldQuestions({ role: "question_asked", question_id: 1, title: "t" } as unknown as SystemEvent);
    expect(o.invalidations).toEqual([{ key: QUESTIONS_QUERY_KEY }]);
  });

  it("question_resolved invalidates the questions query", () => {
    const o = foldQuestions({ role: "question_resolved", agent_id: 1, question_id: 1 } as unknown as SystemEvent);
    expect(o.invalidations).toEqual([{ key: QUESTIONS_QUERY_KEY }]);
  });

  it("fleet graph invalidates on spawn and update", () => {
    const spawn = { role: "agent_spawned", agent_id: 1, snapshot: baseAgent } as unknown as SystemEvent;
    expect(foldFleetGraph(spawn).invalidations.map((i) => i.key[0])).toContain(FLEET_GRAPH_KEY_PREFIX[0]);
  });
});

describe("foldAgainstCache — the dispatch", () => {
  function ctxWith(cache: Map<string, unknown>) {
    return {
      getQueryData: (key: readonly unknown[]) =>
        cache.get(JSON.stringify(key)),
      setQueryData: (key: readonly unknown[], value: unknown) => {
        cache.set(JSON.stringify(key), value);
      },
      invalidateQueries: () => undefined,
    };
  }

  it("emits questions invalidations from a question event", () => {
    const cache = new Map<string, unknown>();
    cache.set(JSON.stringify(AGENTS_QUERY_KEY), [baseAgent]);
    const outcome = foldAgainstCache(ctxWith(cache), {
      role: "question_resolved",
      agent_id: 1,
      question_id: 1,
    } as unknown as SystemEvent);
    expect(outcome.invalidations.map((i) => JSON.stringify(i.key))).toContain(
      JSON.stringify(QUESTIONS_QUERY_KEY),
    );
  });

  it("events that touch nothing produce NO_FOLD", () => {
    const cache = new Map<string, unknown>();
    cache.set(JSON.stringify(AGENTS_QUERY_KEY), [baseAgent]);
    const outcome = foldAgainstCache(ctxWith(cache), {
      role: "token_usage",
      agent_id: 1,
      tokens: 1,
    } as unknown as SystemEvent);
    expect(outcome.writes).toEqual([]);
    expect(outcome.invalidations).toEqual([]);
  });
});

it("repairs only the changed agent's shared context and repairs it after reconnect", async () => {
  const { RECONNECT_QUERY_KEYS } = await import("./index");
  const ctx = { getQueryData: () => undefined, setQueryData: vi.fn(), invalidateQueries: vi.fn() };
  applyEvent(ctx, { role: "to_user_changed", agent_id: 17 });
  expect(ctx.invalidateQueries.mock.calls).toEqual([[["to-user", 17]]]);
  expect(RECONNECT_QUERY_KEYS).toContainEqual(["to-user"]);
});

it("refreshes only the changed agent's Ongoing document and refreshes it after reconnect", async () => {
  const { RECONNECT_QUERY_KEYS } = await import("./index");
  const ctx = { getQueryData: () => undefined, setQueryData: vi.fn(), invalidateQueries: vi.fn() };
  applyEvent(ctx, { role: "ongoing_changed", agent_id: 17 });
  expect(ctx.invalidateQueries.mock.calls).toEqual([[["ongoing", 17]]]);
  expect(RECONNECT_QUERY_KEYS).toContainEqual(["ongoing"]);
});

it("repairs both workspace panel queries with one runner startup resync", () => {
  const ctx = { getQueryData: () => undefined, setQueryData: vi.fn(), invalidateQueries: vi.fn() };
  applyEvent(ctx, { role: "workspace_panels_resync", agent_id: 0 });
  expect(ctx.invalidateQueries.mock.calls).toEqual([[["to-user"]], [["ongoing"]]]);
});
