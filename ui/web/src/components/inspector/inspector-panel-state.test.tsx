import { screen, waitFor } from "@testing-library/react";
import { useStore } from "@/lib/state/store";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { cleanupInspectorTest, getAgentInspectLive, liveFixture, render, setupInspectorTest } from "./inspector-test-mock";
import { InspectorPanel } from "./inspector-panel";

beforeEach(setupInspectorTest);
afterEach(async () => {
  await cleanupInspectorTest();
  useStore.setState({ activeId: null, inspectorFocus: null });
});

describe("InspectorPanel", () => {


  it("omits activity sections with an empty background work response", async () => {
    getAgentInspectLive.mockResolvedValue(liveFixture({ shells: [], config_overlay: {} }));
    render(<InspectorPanel agentId={1} />);

    await waitFor(() => expect(screen.queryByLabelText("Configuration loading")).toBeNull());
    expect(screen.queryByRole("region", { name: "Background Shells" })).toBeNull();
    expect(screen.queryByRole("region", { name: "Sub-Agents" })).toBeNull();
  });

  it("does not render observation details", async () => {
    getAgentInspectLive.mockResolvedValue(liveFixture());
    render(<InspectorPanel agentId={1} />);
    await waitFor(() => expect(screen.queryByLabelText("Configuration loading")).toBeNull());
    expect(screen.queryByText("Observation")).toBeNull();
    expect(screen.queryByText(/Machine probe:/)).toBeNull();
  });

});
