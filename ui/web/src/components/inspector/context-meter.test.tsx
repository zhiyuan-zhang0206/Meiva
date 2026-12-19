import { cleanup, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { WallClockProvider } from "@/lib/transport/transport-context";
import { renderWithProviders as render } from "@/test-support/render";

import { ContextMeter } from "./context-meter";
import { CurrentInspector } from "./inspector-panel";

afterEach(() => {
  cleanup();
});

describe("ContextMeter", () => {
  it("renders used/window occupancy and clamps the gauge fill", () => {
    render(<ContextMeter contextTokens={1_200} maxContextTokens={1_000} />);
    expect(screen.getByTestId("context-meter").textContent).toBe("Context: 1.2k/1.0k tokens");
    expect(screen.getByTestId("context-meter-fill").getAttribute("style")).toContain("width: 100%");
  });

  it("renders the used count alone when the window is unknown", () => {
    render(<ContextMeter contextTokens={500} maxContextTokens={0} />);
    expect(screen.queryByTestId("context-meter-fill")).toBeNull();
    expect(screen.getByTestId("context-meter").textContent).toBe("Context: 500 tokens");
  });
});

describe("Inspector Context section", () => {
  it("shows the snapshot reading for an external harness without a capability gate", () => {
    render(
      <WallClockProvider wallNow={() => 0}>
        <CurrentInspector
          metadata={{
            node: "mini",
            harness: "claude_code",
            context_usage: { used_tokens: 150, window_tokens: 1_000 },
          }}
        />
      </WallClockProvider>,
    );
    expect(screen.getByText("Context")).toBeTruthy();
    expect(screen.getByTestId("inspector-context-used").textContent).toBe("150 / 1.0k");
  });

  it("hides the Context section when the snapshot carries no reading", () => {
    render(
      <WallClockProvider wallNow={() => 0}>
        <CurrentInspector metadata={{ node: "mini", harness: "codex" }} />
      </WallClockProvider>,
    );
    expect(screen.queryByText("Context")).toBeNull();
  });
});
