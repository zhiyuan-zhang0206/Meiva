import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { renderWithBrowser } from "@/test-support/render";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fakeBrowser } from "@/lib/browser/testing";
import { useStore } from "@/lib/state/store";
import { transport } from "@/test-support/fake-api";
import { ApiProvider, WallClockProvider } from "@/lib/transport/transport-context";

import { INSPECTOR_ACTIVITY_WINDOWS, type FrozenChatAgent, type FrozenInspectorFacts } from "@/lib/contracts/types";
import { cleanupInspectorTest, createInspectorQueryClient, fixture, getAgentInspectLive, getAgentInspectStatistics, panelState, QueryClientProvider, render, setupInspectorTest } from "./inspector-test-mock";

import { CurrentInspector, InspectorPanel } from "./inspector-panel";

beforeEach(setupInspectorTest);
afterEach(cleanupInspectorTest);

describe("InspectorPanel desktop", () => {
  beforeEach(() => {
    window.innerWidth = 1024;
  });

  it("renders nothing while closed", () => {
    panelState.open = false;
    const { container } = render(<InspectorPanel agentId={1} />);
    expect(container.querySelector("aside")).toBeNull();
    expect(getAgentInspectStatistics).not.toHaveBeenCalled();
    expect(getAgentInspectLive).not.toHaveBeenCalled();
  });
});

describe("InspectorPanel mobile", () => {
  beforeEach(() => {
    window.innerWidth = 375;
  });

  it("renders nothing while closed (overlay removed)", () => {
    panelState.open = false;
    const { container } = render(<InspectorPanel agentId={1} />);
    expect(container.querySelector("aside")).toBeNull();
    expect(getAgentInspectStatistics).not.toHaveBeenCalled();
    expect(getAgentInspectLive).not.toHaveBeenCalled();
  });

  it("multiple hidden inspector observers issue zero inspect requests", () => {
    panelState.open = false;
    render(
      <>
        <InspectorPanel agentId={1} />
        <InspectorPanel agentId={1} />
      </>,
    );
    expect(getAgentInspectStatistics).not.toHaveBeenCalled();
    expect(getAgentInspectLive).not.toHaveBeenCalled();
  });

});


it("keeps the original metric sections and omits identity, status and unsupported Activity controls for signed archives", async () => {
  const pin = "c".repeat(64);
  const first: FrozenChatAgent = {
    agent: "0190a000-0000-7000-8000-000000000001", alias: "1", host: "fixture-host",
    label: "Private label already in the title bar", parent_alias: null,
    harness: "codex", original_machine: "original fixture machine",
  };
  const second: FrozenChatAgent = {
    ...first, agent: "0190a000-0000-7000-8000-000000000002", alias: "2", original_machine: null,
  };
  const read = vi.fn((id: number): Promise<FrozenInspectorFacts> => id === 1
    ? Promise.resolve({ state: "ready", agent: first.agent, alias: first.alias, host: first.host,
        harness: first.harness, manifest_sha256: pin, spawned_at: "2026-12-13T08:00:00Z",
        llm_model: "fixture-first-model", reasoning_effort: "high" })
    : Promise.reject(new Error("Fixture host unavailable")));
  const reader = {
    read,
    identity: (id: number) => id === 1 ? first : second,
    manifestSha256: () => pin,
  };
  const qc = createInspectorQueryClient();
  function page(id: number) {
    return (
      <QueryClientProvider client={qc}>
        <ApiProvider api={{ ...transport, frozenInspector: reader }}>
          <InspectorPanel agentId={id} />
        </ApiProvider>
      </QueryClientProvider>
    );
  }
  const browser = fakeBrowser({ session: {
    "meiva.frozen-chat.inspector:1": "1", "meiva.frozen-chat.inspector:2": "1",
  } });
  try {
    act(() => useStore.setState({ activeId: 1 }));
    const surface = renderWithBrowser(page(1), { browser });
    expect(await screen.findByText("Fixture First Model")).toBeTruthy();
    const aside = screen.getByRole("complementary");
    const headings = Array.from(aside.querySelectorAll("section > div:first-child > span"), (el) => el.textContent);
    expect(headings).toEqual(["Configuration", "Activity"]);
    const configuration = screen.getByText("Configuration").closest("section")!;
    expect(within(configuration).getByText("original fixture machine")).toBeTruthy();
    expect(within(configuration).getByText("Codex")).toBeTruthy();
    expect(within(configuration).getByText("Fixture First Model")).toBeTruthy();
    expect(within(configuration).getByText("High")).toBeTruthy();
    expect(screen.queryByText("Liveness")).toBeNull();
    expect(screen.queryByText("Created")).toBeNull();
    expect(screen.queryByText("Status")).toBeNull();
    const activity = screen.getByText("Activity").closest("section")!;
    expect(activity.querySelector(".lucide-activity")).toBeTruthy();
    expect(within(activity).getByText("No data")).toBeTruthy();
    expect(within(activity).queryByText("Tokens")).toBeNull();
    expect(within(activity).queryByRole("button")).toBeNull();
    expect(screen.queryByText(/Agent details|Private label already in the title bar/)).toBeNull();
    const viewport = aside.querySelector<HTMLDivElement>('[data-slot="scroll-area-viewport"]')!;
    viewport.scrollTop = 120;
    act(() => useStore.setState({ activeId: 2 }));
    surface.rerender(page(2));
    expect(viewport.scrollTop).toBe(0);
    await waitFor(() => expect(read).toHaveBeenLastCalledWith(2, expect.any(AbortSignal)));
    expect(await screen.findByText("fixture-host")).toBeTruthy();
    expect(screen.queryByText("Fixture First Model")).toBeNull();
    expect(screen.getByText("Windowed inspector data unavailable")).toBeTruthy();
    expect(screen.queryByText("No data")).toBeNull();
    expect(screen.getByText("Failed to load")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Retry inspector" }));
    await waitFor(() => expect(read.mock.calls.filter(([id]) => id === 2)).toHaveLength(2));
    expect(screen.queryByRole("button", { name: /refresh/i })).toBeNull();
    expect(getAgentInspectStatistics).not.toHaveBeenCalled();
    expect(getAgentInspectLive).not.toHaveBeenCalled();
    browser.session.remove("meiva.frozen-chat.inspector:2");
    surface.rerender(page(2));
    expect(screen.queryByRole("complementary")).toBeNull();
  } finally {
    act(() => useStore.setState({ activeId: null }));
  }
});


it("renders the five issued Activity windows through the original metrics without a network refresh", async () => {
  const asOf = "2026-12-13T08:25:14.058208Z";
  const pin = "c".repeat(64);
  const row: FrozenChatAgent = {
    agent: "0190a000-0000-7000-8000-000000000001", alias: "1", host: "fixture-host",
    original_machine: null, label: null, parent_alias: null, harness: "codex",
  };
  const scope: FrozenInspectorFacts = {
    state: "ready", ...row, manifest_sha256: pin, spawned_at: asOf,
    activity: {
      as_of: asOf,
      windows: INSPECTOR_ACTIVITY_WINDOWS.map((hours, index) => ({
        agent_id: 1, window_hours: hours, applied_window_hours: hours,
        cost: {
          ...fixture().cost, cost_usd_api: index / 100, cost_usd_subscription: 0.004,
          llm_calls: 20 + index, cache_hit_pct: 27.5, tokens_in: 2000, tokens_out: 1000,
        },
      })),
    },
  };
  const read = vi.fn(() => Promise.resolve(scope));
  const browser = fakeBrowser({ session: { "meiva.frozen-chat.inspector:1": "1" } });
  try {
    act(() => useStore.setState({ activeId: 1 }));
    renderWithBrowser(
      <QueryClientProvider client={createInspectorQueryClient()}>
        <ApiProvider api={{
          ...transport, frozenInspector: { read, identity: () => row, manifestSha256: () => pin },
        }}>
          <InspectorPanel agentId={1} />
        </ApiProvider>
      </QueryClientProvider>,
      { browser },
    );
    const select = await screen.findByRole<HTMLSelectElement>("combobox", { name: "Cost + activity window" });
    expect(Array.from(select.options, (option) => option.textContent)).toEqual(["All", "5m", "1h", "24h", "7d"]);
    const activity = screen.getByText("Activity").closest("section")!;
    expect(activity.querySelector("time")?.getAttribute("datetime")).toBe(asOf);
    expect(within(activity).getByText(/As of/)).toBeTruthy();
    fireEvent.change(select, { target: { value: "all" } });
    expect(within(activity).getByText("20")).toBeTruthy();
    expect(within(activity).queryByText("Cost (API)")).toBeNull();
    fireEvent.change(select, { target: { value: "1" } });
    expect(within(activity).getByText("22")).toBeTruthy();
    expect(within(activity).getByText("2.0k / 1.0k")).toBeTruthy();
    expect(within(activity).getByText("27.50%")).toBeTruthy();
    expect(within(activity).getByTestId("inspector-cost-api").textContent).toBe("$0.0200");
    expect(within(activity).getByTestId("inspector-cost-subscription").textContent).toBe("$0.0040");
    expect(within(activity).queryByRole("button", { name: /refresh/i })).toBeNull();
    expect(read).toHaveBeenCalledOnce();
    expect(getAgentInspectStatistics).not.toHaveBeenCalled();
  } finally {
    act(() => useStore.setState({ activeId: null }));
  }
});


it("focuses current Subagents and renders background activity on idling hidden agents", () => {
  const common = {
    source: "platform",
    harness: "codex", node: "mini", model: "worker-model", last_active_at: null,
    active_shells_count: 0, active_schedules_count: 0, active_workers_count: 0,
    status: "idling", display_to_user: false,
  } as const;
  const focused = vi.fn();
  const { container } = render(<WallClockProvider wallNow={() => 0}><CurrentInspector
    focusSection="subagents"
    onSectionFocused={focused}
    metadata={{ node: "mini", harness: "codex", subagents: [
      { ...common, agent: "0190a000-0000-7000-8000-000000000010", alias: "9101", status: "running", label: "Running checks" },
      { ...common, agent: "0190a000-0000-7000-8000-000000000011", alias: "9122", status: "running", label: "Visible checks", display_to_user: true },
      { ...common, agent: "0190a000-0000-7000-8000-000000000012", alias: "9123", label: "Finished checks" },
      { ...common, agent: "0190a000-0000-7000-8000-000000000013", alias: "9102", label: "Background checks",
        active_shells_count: 1, active_schedules_count: 1, active_workers_count: 1 },
    ] }}
  /></WallClockProvider>);
  const section = container.querySelector('[data-inspector-section="subagents"]');
  expect(section).toBe(document.activeElement);
  expect(focused).toHaveBeenCalledOnce();
  const runningLink = screen.getByText("#9694 · Running checks").closest("a");
  expect(runningLink?.getAttribute("href")).toBe("/?agent_id=9694");
  expect(screen.queryByText(/Visible checks|Finished checks/)).toBeNull();
  expect(screen.getByText("#9102 · Background checks")).toBeTruthy();
  expect(screen.getByTitle("1 running shell")).toBeTruthy();
  expect(screen.getByTitle("1 active schedule")).toBeTruthy();
  expect(screen.getByTitle("1 active sub-agent")).toBeTruthy();
  const configuration = screen.getByText("Configuration").closest("section")!;
  expect(within(configuration).getByText("mini")).toBeTruthy();
  expect(within(configuration).getByText("Codex")).toBeTruthy();
  expect(screen.queryByText("Liveness")).toBeNull();
  expect(screen.queryByText("Created")).toBeNull();
});

it("renders harness-internal subagents and active shells in CurrentInspector", () => {
  render(
    <WallClockProvider wallNow={() => Date.parse("2026-12-16T00:05:00Z")}>
      <CurrentInspector
        metadata={{
          node: "mini",
          harness: "antigravity",
          shells: [
            {
              task_id: "shell:0", kind: "shell", source: "platform", harness: null,
              status: "running", label: "dev-box", started_at: "2026-12-16T00:00:00Z",
              inspectable: false, uptime_seconds: null, shell_session_id: 0, expires_at: null,
            },
            {
              task_id: "harness:task-1", kind: "shell", source: "harness", harness: "claude_code",
              status: "running", label: "pnpm test --watch", started_at: "2026-12-16T00:03:00Z",
              inspectable: false, uptime_seconds: null, shell_session_id: null, expires_at: null,
            },
          ],
          subagents: [
            {
              source: "harness", agent: null, external_id: "conv-abc", alias: null,
              label: "Codebase Researcher", status: "running", harness: "antigravity", node: "mini",
              model: null, started_at: "2026-12-16T00:04:00Z", last_active_at: "2026-12-16T00:04:00Z",
              display_to_user: false, active_shells_count: 0, active_schedules_count: 0, active_workers_count: 1,
            },
            {
              source: "harness", agent: null, external_id: "task-2", alias: null,
              label: "Explore repo", status: "running", harness: "claude_code", node: "mini",
              model: null, started_at: "2026-12-16T00:04:30Z", last_active_at: "2026-12-16T00:04:30Z",
              display_to_user: false, active_shells_count: 0, active_schedules_count: 0, active_workers_count: 0,
            },
          ],
        }}
      />
    </WallClockProvider>,
  );

  const shellsRegion = screen.getByRole("region", { name: "Background Shells" });
  expect(within(shellsRegion).getByText("2")).toBeTruthy();
  expect(within(shellsRegion).getByText("dev-box")).toBeTruthy();
  expect(within(shellsRegion).getByText("Shell · #0")).toBeTruthy();
  expect(within(shellsRegion).getByText("pnpm test --watch")).toBeTruthy();
  expect(within(shellsRegion).getByText("Shell · Claude Code")).toBeTruthy();
  expect(within(shellsRegion).queryAllByRole("button")).toHaveLength(0);

  const subagentsRegion = screen.getByRole("region", { name: "Sub-Agents" });
  expect(within(subagentsRegion).getByText("2")).toBeTruthy();
  expect(within(subagentsRegion).getByText("Codebase Researcher").closest("a")).toBeNull();
  expect(within(subagentsRegion).getByText("Antigravity session")).toBeTruthy();
  expect(within(subagentsRegion).getByText("Explore repo").closest("a")).toBeNull();
  expect(within(subagentsRegion).getByText("Claude Code session")).toBeTruthy();
  expect(within(subagentsRegion).getByTitle("1 active sub-agent")).toBeTruthy();
});

it("navigates to live platform subagent UUID when alias is absent", () => {
  const workerUuid = "0190a000-0000-7000-8000-000000000099";
  render(
    <WallClockProvider wallNow={() => 0}>
      <CurrentInspector
        metadata={{
          node: "mini",
          harness: "codex",
          subagents: [{
            source: "platform",
            agent: workerUuid,
            external_id: null,
            alias: null,
            label: "Unnamed worker",
            status: "running",
            harness: "codex",
            node: "mini",
            model: "worker-model",
            started_at: null,
            last_active_at: null,
            display_to_user: false,
            active_shells_count: 0,
            active_schedules_count: 0,
            active_workers_count: 0,
          }],
        }}
      />
    </WallClockProvider>,
  );
  const link = screen.getByText("Unnamed worker").closest("a");
  expect(link?.getAttribute("href")).toBe(`/?agent_id=${workerUuid}`);
});
