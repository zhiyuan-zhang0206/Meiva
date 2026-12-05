import {
  notifyManager,
  QueryClient,
  QueryClientProvider as TanstackQueryClientProvider,
  type DefaultOptions,
} from "@tanstack/react-query";
import { cleanup } from "@testing-library/react";

import { capabilitiesForHarness } from "@/test-support/harness-capabilities";
import { renderWithBrowser } from "@/test-support/render";
import type { ReactNode } from "react";
import { vi } from "vitest";

import { projectAgentStatus, USER_SETTING_DEFAULTS } from "@/lib/contracts/types";
import type {
  AgentInspectLive,
  AgentInspectStatistics,
  AgentRoster,
  AgentRow,
  WireAgentCard,
} from "@/lib/contracts/types";
import { useStore } from "@/lib/state/store";
import { realNetwork, startGateway, type TestGateway } from "@/lib/transport/tests/api/api-provider";
import { gatewayRig, type HttpRig } from "@/lib/transport/tests/api/api-provider";
import type { Api } from "@/lib/transport/api";
import { ApiProvider, WallClockProvider } from "@/lib/transport/transport-context";
import { resetStreamHandlers, streamHandlers, TestStreamProvider } from "@/test-support/fake-stream";

const SETTINGS_QUERY_KEY = ["user-settings"] as const;

notifyManager.setScheduler((cb) => {
  cb();
});

export const getAgentInspectStatistics =
  vi.fn<
    (
      agentId: number,
      hours?: number | null,
      signal?: AbortSignal,
    ) => Promise<AgentInspectStatistics>
  >();
export const getAgentInspectLive =
  vi.fn<(agentId: number, signal?: AbortSignal) => Promise<AgentInspectLive>>();
export const getBackgroundTask = vi.fn<Api["getBackgroundTask"]>();
export const getAgentShell = vi.fn<Api["getAgentShell"]>();
export const getAgentRoster = vi.fn<(signal?: AbortSignal) => Promise<AgentRoster>>();
export const getAgent = vi.fn<(id: number, signal?: AbortSignal) => Promise<AgentRow>>();
export const putSetting = vi.fn((key: string, value: unknown) =>
  Promise.resolve({ key, value, updated_at: "2026-06-14T12:00:00Z" }),
);
export const getSettings = vi.fn(() =>
  Promise.resolve({
    settings: [
      {
        key: "display.inspector_open",
        value: panelState.open,
        updated_at: "2026-06-14T12:00:00Z",
      },
    ],
  }),
);

let pageGateway: TestGateway;
let pageRig: HttpRig;
let pageApi: Api;

// meiva:note
// Stands in for the library's QueryClientProvider in the inspector tests: the same
// query client, plus the gateway client the panel's migrated readers require.
export function QueryClientProvider({ client, children }: { client: QueryClient; children: ReactNode }) {
  return (
    <TanstackQueryClientProvider client={client}>
      <WallClockProvider wallNow={() => Date.now()}>
        <ApiProvider api={pageApi}>
          <TestStreamProvider>{children}</TestStreamProvider>
        </ApiProvider>
      </WallClockProvider>
    </TanstackQueryClientProvider>
  );
}

export { streamHandlers };

export const panelState = { open: true, hours: 24 as number | null };

export function setInspectorOpen(open: boolean, qc?: QueryClient) {
  panelState.open = open;
  useStore.getState().setMobileInspectorOpen(open);
  qc?.setQueryData(SETTINGS_QUERY_KEY, {
    ...USER_SETTING_DEFAULTS,
    "display.inspector_open": open,
  });
}

export function setInspectorHours(hours: number | null) {
  panelState.hours = hours;
  useStore.getState().setInspectorHours(hours);
}

export function createInspectorQueryClient(
  defaultOptions: DefaultOptions = { queries: { retry: false } },
): QueryClient {
  const qc = new QueryClient({ defaultOptions });
  qc.setQueryData(SETTINGS_QUERY_KEY, {
    ...USER_SETTING_DEFAULTS,
    "display.inspector_open": panelState.open,
  });
  return qc;
}

export function setTokenUsage(
  qc: QueryClient, context: number, maximum: number, soft = 0, hard = 0,
) {
  qc.setQueryData(["token-usage", 1], {
    input_tokens: context,
    output_tokens: 0,
    reasoning_tokens: 0,
    max_input_tokens: maximum,
    soft_compact_tokens: soft,
    hard_compact_tokens: hard,
  });
}

export async function setupInspectorTest() {
  pageGateway = await startGateway(realNetwork.createServer, () => {
    return { kind: "text", status: 404, body: "unexpected route" };
  });
  pageRig = gatewayRig(pageGateway);
  // meiva:note
  // The panel's own reads stay controllable `vi.fn()`s; the pages read stays on the rig, so
  // a test can still inspect the requests it made. Both arrive through the provider.
  pageApi = {
    ...pageRig.api,
    getAgentInspectStatistics,
    getAgentInspectLive,
    getBackgroundTask,
    getAgentShell,
    getAgentRoster,
    getAgent,
    putSetting,
    getSettings,
  };
  window.innerWidth = 1024;
  setInspectorOpen(true);
  setInspectorHours(24);
  getAgentInspectStatistics.mockResolvedValue(fixture());
  getAgentInspectLive.mockResolvedValue(liveFixture());
  getAgentRoster.mockResolvedValue({ agents: [], ancestors: [] });
  getAgent.mockRejectedValue(new Error("Agent detail unavailable"));
}

export async function cleanupInspectorTest() {
  vi.useRealTimers();
  cleanup();
  getAgentInspectStatistics.mockReset();
  getAgentInspectLive.mockReset();
  getBackgroundTask.mockReset();
  getAgentShell.mockReset();
  getAgentRoster.mockReset();
  getAgent.mockReset();
  putSetting.mockClear();
  getSettings.mockClear();
  window.innerWidth = 1024;
  setInspectorOpen(true);
  setInspectorHours(24);
  resetStreamHandlers();
  await pageGateway.close();
}

export function render(
  ui: React.ReactElement,
  qc = createInspectorQueryClient(),
) {
  if (qc.getQueryData(SETTINGS_QUERY_KEY) === undefined) {
    qc.setQueryData(SETTINGS_QUERY_KEY, {
      ...USER_SETTING_DEFAULTS,
      "display.inspector_open": panelState.open,
    });
  }
  useStore.getState().setMobileInspectorOpen(panelState.open);
  useStore.getState().setInspectorHours(panelState.hours);
  return renderWithBrowser(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

export function renderWithGlobalRetries(ui: React.ReactElement) {
  const qc = createInspectorQueryClient({
    queries: { retry: 3, retryDelay: 0 },
  });
  return renderWithBrowser(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

export function useFrozenClock(iso: string) {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(iso));
}

export function fixture(overrides: Partial<AgentInspectStatistics> = {}): AgentInspectStatistics {
  return {
    agent_id: 1,
    window_hours: 24,
    cost: {
      cost_usd: 0.4213,
      cost_usd_api: 0.4213,
      cost_usd_subscription: 0,
      unpriced_calls: 1,
      unpriced_calls_api: 1,
      unpriced_calls_subscription: 0,
      incomplete_usage_reports: 0,
      llm_calls: 142,
      tokens_in: 1_200_000,
      tokens_out: 84_000,
      tokens_cached: 1_100_000,
      tokens_reasoning: 5_000,
      cache_hit_pct: 91.7,
    },
    ...overrides,
  };
}


type LiveFixtureOverrides = Partial<AgentInspectLive> & {
  shells?: { id: number; name: string | null; created_at: string | null; uptime_seconds: number }[];
  shells_available?: boolean;
};

export function liveFixture({
  shells = [
    { id: 0, name: "dev-server", created_at: new Date(Date.now() - 8040_000).toISOString(), uptime_seconds: 8040 },
    { id: 1, name: null, created_at: null, uptime_seconds: 45 },
    { id: 2, name: "watcher", created_at: new Date(Date.now() - 660_000).toISOString(), uptime_seconds: 660 },
  ],
  shells_available = true,
  ...overrides
}: LiveFixtureOverrides = {}): AgentInspectLive {
  return {
    agent_id: 1,
    machine: "test-host",
    status: "running",
    liveness_state: "online",
    last_probe_at: null,
    background_work: {
      shells_available,
      tasks: shells.map((shell) => {
        const inspectable = Number.isSafeInteger(shell.id) && shell.id >= 0;
        return {
          task_id: `shell:${shell.id}`,
          kind: "shell",
          source: "platform",
          status: "running",
          label: shell.name ?? null,
          started_at: shell.created_at,
          uptime_seconds: shell.uptime_seconds,
          inspectable,
          shell_session_id: inspectable ? shell.id : undefined,
        };
      }),
    },
    schedules: [],
    config_overlay: { llm_model: "claude-opus-4-8", auto_compact_fraction: 0.7 },
    spawned_at: "2026-06-14T12:00:00Z",
    ...overrides,
  };
}

export function rosterFixture(overrides: Partial<WireAgentCard> = {}): AgentRoster {
  const harness = overrides.harness ?? "meiva";
  return {
    agents: [projectAgentStatus({
      agent_id: 1,
      display_to_user: true,
      spawner: "user",
      harness,
      capabilities: capabilitiesForHarness(harness),
      fork_source_agent_id: null,
      status: "idling",
      spawned_at: "2026-06-14T12:00:00Z",
      last_active_at: "2026-06-14T12:00:05Z",
      last_inbound_at: "2026-06-14T12:00:05Z",
      label: null,
      machine: "test-host",
      supports_vision: false,
      llm_model: "claude-opus-4-8", reasoning_effort: "high",
      liveness_state: "online",
      observation: { runtime_owner: "unknown" },
      has_pending_question: false,
      has_unread_user_messages: false,
      ...overrides,
    })],
    ancestors: [],
  };
}
