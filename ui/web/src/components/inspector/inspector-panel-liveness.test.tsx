import { useQuery } from "@tanstack/react-query";
import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { renderWithBrowser } from "@/test-support/render";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { AGENT_DETAIL_QUERY_KEY } from "@/lib/fold/agents";
import {
  cleanupInspectorTest,
  createInspectorQueryClient,
  getAgent,
  getAgentInspectLive,
  getAgentRoster,
  liveFixture,
  QueryClientProvider,
  render,
  rosterFixture,
  setupInspectorTest,
  setTokenUsage,
} from "./inspector-test-mock";




import { InspectorPanel } from "./inspector-panel";

beforeEach(setupInspectorTest);
afterEach(cleanupInspectorTest);

describe("InspectorPanel Configuration section", () => {
  it("renders Machine, Harness, Model, and Effort in left-to-right, top-to-bottom 2x2 order and omits Liveness/Created", async () => {
    getAgentRoster.mockResolvedValue(rosterFixture({ harness: "codex", reasoning_effort: "high" }));
    getAgentInspectLive.mockResolvedValue(
      liveFixture({
        machine: "studio-box",
        config_overlay: { llm_model: "claude-opus-4-8", reasoning_effort: "extra_high" },
      }),
    );
    render(<InspectorPanel agentId={1} />);
    const configurationEl = (await screen.findByText("Configuration")).closest("section")!;
    const configuration = within(configurationEl);
    expect(await configuration.findByText("Codex")).toBeTruthy();
    expect(configuration.getByText("studio-box")).toBeTruthy();
    expect(configuration.getByText("Claude Opus 4.8")).toBeTruthy();
    expect(configuration.getByText("Extra High")).toBeTruthy();
    expect(configuration.queryByText("reasoning_effort")).toBeNull();
    expect(configuration.queryByText("extra_high")).toBeNull();

    const grid = configurationEl.querySelector("div.grid.grid-cols-2");
    expect(grid).not.toBeNull();
    const cellLabels = Array.from(grid!.children).map((cell) => cell.querySelector("span")?.textContent);
    expect(cellLabels).toEqual(["Machine", "Harness", "Model", "Effort"]);

    expect(screen.queryByText("Liveness")).toBeNull();
    expect(screen.queryByText("Created")).toBeNull();
    expect(screen.queryByText("Status")).toBeNull();
  });

  it("falls back to the agent card reasoning_effort when config_overlay omits it", async () => {
    getAgentRoster.mockResolvedValue(rosterFixture({ harness: "antigravity", reasoning_effort: "xhigh" }));
    getAgentInspectLive.mockResolvedValue(liveFixture({ config_overlay: { llm_model: "claude-opus-4-8" } }));
    render(<InspectorPanel agentId={1} />);
    const configuration = within((await screen.findByText("Configuration")).closest("section")!);
    expect(await configuration.findByText("Antigravity")).toBeTruthy();
    expect(configuration.getByText("Extra High")).toBeTruthy();
  });

  it("reads the harness of a hidden agent by ID", async () => {
    getAgentRoster.mockResolvedValue({ agents: [], ancestors: [] });
    getAgent.mockResolvedValue({ ...rosterFixture({ harness: "codex" }).agents[0], agent_id: 7, display_to_user: false });
    getAgentInspectLive.mockResolvedValue(liveFixture({ agent_id: 7 }));
    render(<InspectorPanel agentId={7} />);
    const configuration = (await screen.findByText("Configuration")).closest("section")!;
    expect(await within(configuration).findByText("Codex")).toBeTruthy();
    expect(getAgent).toHaveBeenCalledExactlyOnceWith(7, expect.any(AbortSignal));
  });

  it("falls back to an em dash when the detail read fails", async () => {
    getAgent.mockRejectedValue(new Error("Agent detail unavailable"));
    getAgentRoster.mockResolvedValue({ agents: [], ancestors: [] });
    getAgentInspectLive.mockResolvedValue(liveFixture({ config_overlay: { auto_compact_fraction: 0.7 } }));
    render(<InspectorPanel agentId={1} />);
    const configuration = within((await screen.findByText("Configuration")).closest("section")!);
    expect(configuration.getByText("test-host")).toBeTruthy();
    for (const label of ["Harness", "Model", "Effort"]) {
      const cell = configuration.getByText(label).closest("div");
      expect(within(cell!).getByText("—")).toBeTruthy();
    }
  });
});

describe("InspectorPanel Context section", () => {
  beforeEach(() => {
    getAgentRoster.mockResolvedValue(rosterFixture({ harness: "meiva" }));
  });

  it("shows occupancy plus the soft and hard limits on one row", async () => {
    const qc = createInspectorQueryClient();
    setTokenUsage(qc, 109_600, 1_000_000, 374_000, 512_000);
    render(<InspectorPanel agentId={1} />, qc);
    await waitFor(() => expect(screen.getByText("Context")).toBeTruthy());
    const used = screen.getByTestId("inspector-context-used");
    const limits = screen.getByTestId("inspector-context-limits");
    expect(used.textContent).toBe("109.6k / 1.00M");
    expect(limits.textContent).toBe("374.0k / 512.0k");
    expect(used.parentElement?.parentElement).toBe(limits.parentElement?.parentElement);
  });

  it("opens the shared breakdown as a floating panel under the gauge", async () => {
    const qc = createInspectorQueryClient();
    setTokenUsage(qc, 109_600, 1_000_000, 374_000, 512_000);
    render(<InspectorPanel agentId={1} />, qc);
    const trigger = await screen.findByTestId("context-meter-button");
    expect(trigger.getAttribute("aria-expanded")).toBe("false");
    fireEvent.click(trigger);
    const panel = await screen.findByTestId("context-breakdown-panel");
    expect(trigger.getAttribute("aria-expanded")).toBe("true");
    expect(panel.className).toContain("bottom-full");
    expect(panel.className).not.toContain("top-full");
  });

  it.each(["claude_code", "codex"] as const)("does not present the Meiva mirror as %s context", async (harness) => {
    getAgentRoster.mockResolvedValue(rosterFixture({ harness }));
    const qc = createInspectorQueryClient();
    setTokenUsage(qc, 109_600, 1_000_000, 374_000, 512_000);
    render(<InspectorPanel agentId={1} />, qc);
    await screen.findByText(harness === "codex" ? "Codex" : "Claude Code");
    expect(screen.queryByText("Context")).toBeNull();
    expect(screen.queryByTestId("context-meter-button")).toBeNull();
  });

  it("uses selected detail for a Meiva agent outside the roster without another read", async () => {
    getAgentRoster.mockResolvedValue({ agents: [], ancestors: [] });
    const qc = createInspectorQueryClient();
    qc.setQueryData([...AGENT_DETAIL_QUERY_KEY, 1], rosterFixture({ harness: "meiva" }).agents[0]);
    setTokenUsage(qc, 109_600, 1_000_000, 374_000, 512_000);
    render(<InspectorPanel agentId={1} />, qc);
    expect(await screen.findByTestId("inspector-context-used")).toBeTruthy();
  });

  it("keeps the active detail owner's refresh query usable after subscribing", async () => {
    getAgentRoster.mockResolvedValue({ agents: [], ancestors: [] });
    getAgent.mockResolvedValue(rosterFixture({ harness: "meiva" }).agents[0]);
    const qc = createInspectorQueryClient();
    const key = [...AGENT_DETAIL_QUERY_KEY, 1];
    function DetailOwner() {
      useQuery({ queryKey: key, queryFn: ({ signal }) => getAgent(1, signal) });
      return null;
    }
    setTokenUsage(qc, 109_600, 1_000_000, 374_000, 512_000);
    const view = renderWithBrowser(<QueryClientProvider client={qc}><DetailOwner /></QueryClientProvider>);
    await waitFor(() => expect(qc.getQueryState(key)?.status).toBe("success"));
    view.rerender(<QueryClientProvider client={qc}><DetailOwner /><InspectorPanel agentId={1} /></QueryClientProvider>);
    await screen.findByTestId("inspector-context-used");
    expect(getAgent).toHaveBeenCalledTimes(1);
    await act(async () => { await qc.invalidateQueries({ queryKey: key }); });
    expect(getAgent).toHaveBeenCalledTimes(2);
    expect(qc.getQueryState(key)?.status).toBe("success");
  });

  it("keeps the breakdown trigger visible when the model ceiling is unknown", async () => {
    const qc = createInspectorQueryClient();
    setTokenUsage(qc, 2_900, 0, 0, 0);
    render(<InspectorPanel agentId={1} />, qc);
    const trigger = await screen.findByTestId("context-meter-button");
    expect(trigger.textContent).toContain("Context: 2.9k tokens");
    fireEvent.click(trigger);
    expect(await screen.findByTestId("context-breakdown-panel")).toBeTruthy();
  });

  it("renders no Context section before the first LLM call", async () => {
    render(<InspectorPanel agentId={1} />);
    await waitFor(() => expect(screen.getByText("Activity")).toBeTruthy());
    expect(screen.queryByText("Context")).toBeNull();
  });
});
