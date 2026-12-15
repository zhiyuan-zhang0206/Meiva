// meiva:note
// @vitest-environment happy-dom

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { BrowserProvider } from "../browser/browser-provider";
import { fakeBrowser, type FakeBrowser } from "../browser/testing";
import type { Api } from "../transport/api";
import { cacheOnlyApi } from "../transport/tests/api/api-provider";
import { ApiProvider } from "../transport/transport-context";
import { useStore } from "../state/store";
import { legacyConversationId, type AgentRow, type AgentRoster } from "../contracts/types";
import { AGENTS_QUERY_KEY, useAgents } from "./use-agents";
import { AGENT_DETAIL_QUERY_KEY } from "../fold/agents";
import { useWorkspaceFileHistory } from "../context/workspace-file-history";
import { useWorkspaceFileStore } from "../context/workspace-file-store";

const api: Api = {
  ...cacheOnlyApi(),
  getAgentRoster: vi.fn(),
  getAgent: vi.fn(),
  listAgents: vi.fn(),
  spawnAgent: vi.fn(),
  restartAgent: vi.fn(),
  compact: vi.fn(),
};
function row(agent_id: number, status: AgentRow["status"] = "idling"): AgentRow {
  return { agent_id, status, harness: "meiva",
    capabilities: {
      can_fork: true, can_compact: true, can_attach: true,
      can_restart_while_running: true, has_context_meter: true,
    },
    label: `Test #${agent_id}`, spawner: "user", fork_source_agent_id: null,
    spawned_at: "2026-05-10T00:00:00Z",
    last_active_at: "2026-05-10T00:00:00Z", last_inbound_at: "2026-05-10T00:00:00Z",
    machine: agent_id === 1 ? "test-host" : "runner-a", supports_vision: true,
    llm_model: null, reasoning_effort: null,
    has_pending_question: false,
    has_unread_user_messages: false, liveness_state: "online" };
}
const MOCK_AGENTS = [row(1, "running"), row(2)];
const ACTIVE_ID_KEY = "meiva.active.agent_id";
let _qc: QueryClient;
const noop = () => undefined;
const MESSAGES = {
  agentRow: {
    launchFailedCreated: "Agent #{id} was created. Its launch failed.",
  },
};
// meiva:note
// Each test hands the hook a page of its own: the address it was opened at and the two storage
// areas the port answers from, so a deep link, a remembered selection and a history traversal
// are values the test sets instead of a global it arranges. The history assertions read the
// same page's record: one push per switch, and a traversal rewrites the entry it restores.
let browser: FakeBrowser;
function wrapper({ children }: { children: React.ReactNode }) {
  return React.createElement(
    BrowserProvider,
    { browser },
    React.createElement(NextIntlClientProvider, {
      locale: "en",
      messages: MESSAGES,
      children: React.createElement(
        ApiProvider,
        { api },
        React.createElement(QueryClientProvider, { client: _qc }, children),
      ),
    }),
  );
}
function setUrlSearch(search: string) {
  browser = fakeBrowser({ href: `/${search}`, local: {} });
}
beforeEach(() => {
  vi.clearAllMocks(); setUrlSearch("");
  useStore.setState({ activeId: null, toast: null });
  _qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  vi.mocked(api.getAgentRoster).mockResolvedValue({ agents: MOCK_AGENTS, ancestors: [] });
  vi.mocked(api.getAgent).mockImplementation((id) => Promise.resolve({ ...row(id), display_to_user: false }));
});
afterEach(() => {
  cleanup();
  useWorkspaceFileStore.setState({ activeFile: null, tabs: {}, recent: [] });
  _qc.clear();
  vi.restoreAllMocks();
});

describe("agent switches ride the browser history", () => {
  it("pushes one entry per switch and restores the earlier agent on a traversal", async () => {
    const { result } = renderHook(() => useAgents(noop), { wrapper });
    await waitFor(() => expect(result.current.activeId).toBe(1));
    act(() => result.current.setActiveId(2));
    await waitFor(() => expect(new URL(browser.href()).searchParams.get("agent_id")).toBe("2"));
    expect(browser.actions.pushed).toHaveLength(1);
    act(() => {
      browser.traverse("?agent_id=1");
    });
    await waitFor(() => expect(result.current.activeId).toBe(1));
    expect(browser.actions.pushed).toHaveLength(1);
  });

  it("restores a UUID and a numeric alias through the same history without legacy detail coercion", async () => {
    const uuid = "0190a000-0000-7000-8000-000000000001";
    setUrlSearch(`?agent_id=${uuid}`);
    const { result } = renderHook(() => useAgents(noop), { wrapper });
    await waitFor(() => expect(result.current.activeId).toBe(uuid));
    expect(result.current.activeAgent).toBeUndefined();
    expect(api.getAgent).not.toHaveBeenCalled();
    expect(browser.localValues.get(ACTIVE_ID_KEY)).toBe(uuid);

    act(() => result.current.setActiveId(2));
    await waitFor(() => expect(result.current.activeAgent?.agent_id).toBe(2));
    expect(new URL(browser.href()).searchParams.get("agent_id")).toBe("2");
    expect(browser.actions.pushed).toHaveLength(1);
    act(() => browser.traverse(`?agent_id=${uuid}`));
    await waitFor(() => expect(result.current.activeId).toBe(uuid));
    expect(result.current.activeAgent).toBeUndefined();
    expect(api.getAgent).not.toHaveBeenCalled();
    expect(browser.actions.pushed).toHaveLength(1);
  });

  it.each([
    "agent_id=1e0", "agent_id=01", "agent_id=1%0A", "agent_id=1&agent_id=2",
    "agent_id=9007199254740993", "agent_id=0190a000-0000-7000-8000-000000000001%0A",
  ])("does not replace an explicit invalid address (%s) with a remembered conversation", async (search) => {
    browser = fakeBrowser({ href: `/?${search}`, local: { [ACTIVE_ID_KEY]: "2" } });
    const { result } = renderHook(() => useAgents(noop), { wrapper });
    await waitFor(() => expect(result.current.agents).toHaveLength(2));
    expect(result.current.activeId).toBeNull();
    expect(browser.href()).toContain(search);
    expect(api.getAgent).not.toHaveBeenCalled();
  });

  it("replaces a duplicated query parameter after an explicit sidebar selection", async () => {
    setUrlSearch("?agent_id=1&agent_id=2");
    const { result } = renderHook(() => useAgents(noop), { wrapper });
    await waitFor(() => expect(result.current.agents).toHaveLength(2));
    expect(result.current.activeId).toBeNull();
    act(() => result.current.setActiveId(1));
    expect(new URL(browser.href()).searchParams.getAll("agent_id")).toEqual(["1"]);
    expect(result.current.activeAgent?.agent_id).toBe(1);
  });

  it("opens a file in the conversation still presented during a switch and reloads that conversation", () => {
    setUrlSearch("?agent_id=1");
    const mount = (id: number | null) => renderHook(({ presentedId }) => {
      const agents = useAgents(noop);
      useWorkspaceFileHistory(presentedId ?? legacyConversationId(agents.activeId));
      return agents;
    }, { initialProps: { presentedId: id }, wrapper });
    const page = mount(1);
    act(() => page.result.current.setActiveId(2));
    const selection = browser.href();
    expect(new URL(selection).searchParams.get("agent_id")).toBe("2");

    const file = { agentId: 1, path: "/w/notes.md", machineAgentId: 3 };
    act(() => useWorkspaceFileStore.getState().openFile(file));
    const preview = browser.href();
    expect(new URL(preview).searchParams.get("agent_id")).toBe("1");
    expect(page.result.current.activeId).toBe(1);
    expect(browser.actions.pushed).toHaveLength(2);

    act(() => browser.traverse(selection));
    expect(page.result.current.activeId).toBe(2);
    expect(useWorkspaceFileStore.getState().activeFile).toBeNull();
    page.rerender({ presentedId: 2 });
    act(() => browser.traverse(preview));
    page.rerender({ presentedId: 1 });
    expect(page.result.current.activeId).toBe(1);
    expect(useWorkspaceFileStore.getState().activeFile).toEqual(file);

    page.unmount();
    useStore.getState().setActiveId(null);
    useWorkspaceFileStore.setState({ activeFile: null, tabs: {}, recent: [] });
    expect(mount(null).result.current.activeId).toBe(1);
    expect(useWorkspaceFileStore.getState().activeFile).toEqual(file);
  });
});

describe("bounded roster and independent selection", () => {
  it("replaces cached vision support with authoritative unknown metadata", async () => {
    const { result } = renderHook(() => useAgents(noop), { wrapper });
    await waitFor(() => expect(result.current.activeAgent?.supports_vision).toBe(true));
    vi.mocked(api.getAgentRoster).mockResolvedValue({
      agents: MOCK_AGENTS.map((agent) => ({ ...agent, supports_vision: null })), ancestors: [],
    });
    await act(async () => { await _qc.invalidateQueries({ queryKey: AGENTS_QUERY_KEY }); });
    await waitFor(() => expect(result.current.activeAgent?.supports_vision).toBeNull());
    expect(result.current.activeAgent?.status).toBe("running");
    expect(result.current.agents).toHaveLength(2);
    expect(api.listAgents).not.toHaveBeenCalled();
    vi.mocked(api.getAgent).mockResolvedValue({ ...row(99), display_to_user: false, supports_vision: null });
    act(() => result.current.setActiveId(99));
    await waitFor(() => expect(result.current.activeAgent?.agent_id).toBe(99));
    await waitFor(() => expect(result.current.activeAgent?.supports_vision).toBeNull());
  });
  it("loads one visible tree without reading the directory", async () => {
    vi.mocked(api.getAgentRoster).mockResolvedValue({ agents: [row(3)], ancestors: [{ agent_id: 2, spawner: "user", fork_source_agent_id: null }] });
    const { result } = renderHook(() => useAgents(noop), { wrapper });
    await waitFor(() => expect(result.current.agents).toHaveLength(1));
    expect(result.current.ancestors).toHaveLength(1);
    expect(api.listAgents).not.toHaveBeenCalled();
  });
  it("reads a deep-linked hidden agent by ID without changing selection", async () => {
    setUrlSearch("?agent_id=999");
    const { result } = renderHook(() => useAgents(noop), { wrapper });
    await waitFor(() => expect(result.current.activeAgent?.agent_id).toBe(999));
    expect(api.getAgent).toHaveBeenCalledWith(999, expect.any(AbortSignal));
    expect(api.listAgents).not.toHaveBeenCalled();
    expect(result.current.agents).toEqual(MOCK_AGENTS);
    expect(result.current.activeId).toBe(999);
  });
  it("falls back to the remembered selection when the address names no agent", async () => {
    browser = fakeBrowser({ href: "/", local: { [ACTIVE_ID_KEY]: "2" } });
    const { result } = renderHook(() => useAgents(noop), { wrapper });
    await waitFor(() => expect(result.current.activeId).toBe(2));
    expect(new URL(browser.href()).searchParams.get("agent_id")).toBe("2");
  });
  it("retains a selected agent as it becomes hidden", async () => {
    useStore.setState({ activeId: 2 });
    const { result } = renderHook(() => useAgents(noop), { wrapper });
    await waitFor(() => expect(result.current.activeAgent?.agent_id).toBe(2));
    act(() => { _qc.setQueryData(AGENTS_QUERY_KEY, { agents: [MOCK_AGENTS[0]], ancestors: [] }); });
    await waitFor(() => expect(result.current.activeAgent?.display_to_user).toBe(false));
    expect(result.current.activeId).toBe(2);
  });
  // meiva:note
  // The two selection paths are separate facts, so they are two cases: a page whose address names an
  // agent wins over the remembered one, and a page that names none falls back to it. The storage
  // seed differs from the selection the cases land on, so a write that never happens (or lands on
  // another key) fails the assertion instead of passing on the seed.
  it("URL selection overrides remembered selection and persists later changes", async () => {
    browser = fakeBrowser({ href: "/?agent_id=2", local: { [ACTIVE_ID_KEY]: "3" } });
    const { result } = renderHook(() => useAgents(noop), { wrapper });
    await waitFor(() => expect(result.current.activeId).toBe(2));
    act(() => result.current.setActiveId(1));
    await waitFor(() => expect(browser.localValues.get(ACTIVE_ID_KEY)).toBe("1"));
    expect(new URL(browser.href()).searchParams.get("agent_id")).toBe("1");
  });
  it("cancels obsolete hidden detail and retains only the current detail cache", async () => {
    let oldSignal: AbortSignal | undefined;
    vi.mocked(api.getAgent).mockImplementation((id, signal) => {
      if (id === 99) { oldSignal = signal; return new Promise(() => undefined); }
      return Promise.resolve({ ...row(id), display_to_user: false });
    });
    useStore.setState({ activeId: 99 });
    const { result } = renderHook(() => useAgents(noop), { wrapper });
    await waitFor(() => expect(oldSignal).toBeDefined());
    act(() => result.current.setActiveId(100));
    await waitFor(() => expect(result.current.activeAgent?.agent_id).toBe(100));
    expect(oldSignal?.aborted).toBe(true);
    await waitFor(() => expect(_qc.getQueryData([...AGENT_DETAIL_QUERY_KEY, 99])).toBeUndefined());
  });
});

describe("useAgents.spawn", () => {
  it("success → calls api.spawnAgent() + setActiveId(new id) + returns id", async () => {
    vi.mocked(api.spawnAgent).mockResolvedValue({ id: 42 });
    const { result } = renderHook(() => useAgents(noop), { wrapper });
    await waitFor(() => {
      expect(result.current.activeId).toBe(1);
    });

    let returned: number | null = null;
    await act(async () => {
      returned = await result.current.spawn();
    });

    expect(api.spawnAgent).toHaveBeenCalledWith({}, expect.any(String));
    expect(returned).toBe(42);
    expect(useStore.getState().activeId).toBe(42);
  });

  it("model and effort ride inside config", async () => {
    vi.mocked(api.spawnAgent).mockResolvedValue({ id: 61 });
    const { result } = renderHook(() => useAgents(noop), { wrapper });
    await waitFor(() => {
      expect(result.current.activeId).toBe(1);
    });

    await act(async () => {
      await result.current.spawn(undefined, "claude-sonnet-5", "high");
    });

    expect(api.spawnAgent).toHaveBeenCalledWith({
      config: { llm_model: "claude-sonnet-5", reasoning_effort: "high" },
    }, expect.any(String));
  });

  it("with machine arg → forwarded to api.spawnAgent({machine})", async () => {
    vi.mocked(api.spawnAgent).mockResolvedValue({ id: 50 });
    const { result } = renderHook(() => useAgents(noop), { wrapper });
    await waitFor(() => {
      expect(result.current.activeId).toBe(1);
    });

    await act(async () => {
      await result.current.spawn("runner-a");
    });

    expect(api.spawnAgent).toHaveBeenCalledWith({ machine: "runner-a" }, expect.any(String));
  });

  it("failure → calls showError + returns null + does not change activeId", async () => {
    const showError = vi.fn();
    vi.mocked(api.spawnAgent).mockRejectedValue(new Error("boom"));
    const { result } = renderHook(() => useAgents(showError), { wrapper });
    await waitFor(() => {
      expect(result.current.activeId).toBe(1);
    });

    let returned: number | null | undefined;
    await act(async () => {
      returned = await result.current.spawn();
    });

    expect(returned).toBeNull();
    expect(showError).toHaveBeenCalledWith(expect.stringContaining("Spawn failed"));
    expect(showError).toHaveBeenCalledWith(expect.stringContaining("boom"));
    // activeId stays 1, did not switch to null
    expect(useStore.getState().activeId).toBe(1);
  });

  it("releases a spawn placeholder after authoritative repair even if the agent already hidden", async () => {
    let resolveSpawn!: (value: { id: number }) => void;
    let resolveRoster!: (value: AgentRoster) => void;
    vi.mocked(api.spawnAgent).mockImplementation(() => new Promise((resolve) => { resolveSpawn = resolve; }));
    const { result } = renderHook(() => useAgents(noop), { wrapper });
    await waitFor(() => expect(result.current.activeId).toBe(1));
    vi.mocked(api.getAgentRoster).mockImplementation(() => new Promise((resolve) => { resolveRoster = resolve; }));
    // Selection may move before the new agent's ID read settles.
    vi.mocked(api.getAgent).mockImplementation(() => new Promise(() => { /* ID detail remains in flight. */ }));
    let pending!: Promise<number | null>;
    act(() => { pending = result.current.spawn(); });
    await waitFor(() => expect(result.current.pendingSpawnCount).toBe(1));
    act(() => { resolveSpawn({ id: 7 }); });
    await waitFor(() => expect(result.current.activeId).toBe(7));
    act(() => { result.current.setActiveId(1); });
    expect(result.current.pendingSpawnCount).toBe(1);
    await act(async () => {
      resolveRoster({ agents: MOCK_AGENTS, ancestors: [] });
      await pending;
    });
    expect(result.current.pendingSpawnCount).toBe(0);
    expect(result.current.agents.some((agent) => agent.agent_id === 7)).toBe(false);
  });
});

describe("useAgents.fork", () => {
  it("defaults to source agent's machine — fork lands on the same node", async () => {
    vi.mocked(api.spawnAgent).mockResolvedValue({ id: 99 });
    const { result } = renderHook(() => useAgents(noop), { wrapper });
    await waitFor(() => {
      expect(result.current.activeId).toBe(1);
    });

    let returned: number | null = null;
    await act(async () => {
      returned = await result.current.fork(2);
    });

    // source id=2 in MOCK_AGENTS has machine='runner-a' → fork passes it through by default
    expect(api.spawnAgent).toHaveBeenCalledWith({ fork_from: 2, machine: "runner-a" }, expect.any(String));
    expect(returned).toBe(99);
    expect(useStore.getState().activeId).toBe(99);
  });

  it("forks a selected hidden conversation from the detail cache", async () => {
    const hidden = {
      ...MOCK_AGENTS[0],
      agent_id: 9,
      machine: "hidden-host",
      status: "idling" as const,
      display_to_user: false,
    };
    _qc.setQueryData([...AGENT_DETAIL_QUERY_KEY, hidden.agent_id], hidden);
    setUrlSearch("?agent_id=9");
    vi.mocked(api.spawnAgent).mockResolvedValue({ id: 43 });

    const { result } = renderHook(() => useAgents(noop), { wrapper });
    await waitFor(() => expect(result.current.activeId).toBe(9));
    await act(async () => {
      await result.current.fork(9);
    });

    expect(api.spawnAgent).toHaveBeenCalledWith({
      fork_from: 9,
      machine: "hidden-host",
    }, expect.any(String));
  });

  it("fork with prompt → passes prompt + prompt_source 'user'", async () => {
    vi.mocked(api.spawnAgent).mockResolvedValue({ id: 77 });
    const { result } = renderHook(() => useAgents(noop), { wrapper });
    await waitFor(() => {
      expect(result.current.activeId).toBe(1);
    });

    await act(async () => {
      await result.current.fork(2, "explore the auth flow");
    });

    expect(api.spawnAgent).toHaveBeenCalledWith({
      fork_from: 2,
      machine: "runner-a",
      prompt: "explore the auth flow",
      prompt_source: "user",
    }, expect.any(String));
  });

  it("missing source is confirmed by its detail read before refusing a fork", async () => {
    vi.mocked(api.getAgent).mockRejectedValue(new Error("Agent not found"));
    // fail-fast: the button should never appear for a non-existent
    // agent; receiving a stale id is a UI bug. Silent fallback would
    // mask it (the AGENTS.md "missing-required-field → empty fallback" anti-pattern).
    const showError = vi.fn();
    vi.mocked(api.spawnAgent).mockResolvedValue({ id: 100 });
    const { result } = renderHook(() => useAgents(showError), { wrapper });
    await waitFor(() => {
      expect(result.current.activeId).toBe(1);
    });

    let returned: number | null | undefined;
    await act(async () => {
      returned = await result.current.fork(9999);  // non-existent source id
    });

    expect(api.spawnAgent).not.toHaveBeenCalled();
    expect(returned).toBeNull();
    expect(showError).toHaveBeenCalledWith(expect.stringContaining("Agent not found"));
  });

  it("failure → showError + returns null", async () => {
    const showError = vi.fn();
    vi.mocked(api.spawnAgent).mockRejectedValue(new Error("fork-boom"));
    const { result } = renderHook(() => useAgents(showError), { wrapper });
    await waitFor(() => {
      expect(result.current.activeId).toBe(1);
    });

    let returned: number | null | undefined;
    await act(async () => {
      returned = await result.current.fork(2);
    });

    expect(returned).toBeNull();
    expect(showError).toHaveBeenCalledWith(expect.stringContaining("Fork failed"));
    expect(showError).toHaveBeenCalledWith(expect.stringContaining("fork-boom"));
  });
});

describe("useAgents.restart", () => {
  it("success → calls api.restartAgent(id, { message })", async () => {
    vi.mocked(api.restartAgent).mockResolvedValue({ status: "enqueued" });
    const { result } = renderHook(() => useAgents(noop), { wrapper });
    await waitFor(() => {
      expect(result.current.activeId).toBe(1);
    });

    await act(async () => {
      await result.current.restart(1, "restarting");
    });

    expect(api.restartAgent).toHaveBeenCalledWith(1, { message: "restarting" });
  });

  it("failure → showError + does not throw", async () => {
    const showError = vi.fn();
    vi.mocked(api.restartAgent).mockRejectedValue(new Error("restart-boom"));
    const { result } = renderHook(() => useAgents(showError), { wrapper });
    await waitFor(() => {
      expect(result.current.activeId).toBe(1);
    });

    await act(async () => {
      await result.current.restart(1, "restarting");
    });

    expect(showError).toHaveBeenCalledWith(expect.stringContaining("Restart failed"));
    expect(showError).toHaveBeenCalledWith(expect.stringContaining("restart-boom"));
  });

  it("isPending → pendingActions[id]='restarting'", async () => {
    let resolve: ((v: { status: "enqueued" }) => void) | undefined;
    vi.mocked(api.restartAgent).mockImplementation(
      () => new Promise((res) => { resolve = res; }),
    );
    const { result } = renderHook(() => useAgents(noop), { wrapper });
    await waitFor(() => {
      expect(result.current.activeId).toBe(1);
    });

    let rp: Promise<void>;
    act(() => {
      rp = result.current.restart(2, "restarting");
    });

    await waitFor(() => {
      expect(result.current.pendingActions[2]).toBe("restarting");
    });

    await act(async () => {
      resolve!({ status: "enqueued" });
      await rp!;
    });
  });
});

// ─────────────────────────────────────────────────────────────
// agentsError → showError
// ─────────────────────────────────────────────────────────────
