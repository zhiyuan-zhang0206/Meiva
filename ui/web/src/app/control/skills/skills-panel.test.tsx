import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, screen, waitFor } from "@testing-library/react";
import { fakeNavigation, navigationWrapper } from "@/lib/browser/navigation/testing";
import { WallClockProvider } from "@/lib/transport/transport-context";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { SkillsView } from "@/lib/contracts/types";

import SkillsPage from "./skills-panel";
import { renderWithApi as render } from "@/test-support/render";
import { resetTransport, transport } from "@/test-support/fake-api";
beforeEach(() => {
  resetTransport();
});


// meiva:link ui/web/src/docs/frontend-state/frontend-state.md
const navigation = fakeNavigation();

afterEach(cleanup);
beforeEach(() => {
  vi.restoreAllMocks();
  navigation.moves.length = 0;
});

function wrap(ui: React.ReactElement) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  // meiva:link ui/web/src/docs/frontend-components/control-page-load.md
  const Page = navigationWrapper(navigation);
  return render(
    <WallClockProvider wallNow={() => Date.now()}>
      <Page>
        <QueryClientProvider client={qc}>{ui}</QueryClientProvider>
      </Page>
    </WallClockProvider>,
  );
}

const SKILLS: SkillsView = {
  skills: [
    { name: "alpha", layer: "core", enabled: true, modified_locally: false },
    { name: "beta", layer: "plugin", enabled: true, modified_locally: false },
    { name: "gamma", layer: "machine", enabled: false, modified_locally: false },
    { name: "stray", layer: "untracked", enabled: false, modified_locally: false },
  ],
};

describe("SkillsPage", () => {
  it("loading shows a spinner", () => {
    transport.getSkills.mockReturnValue(new Promise(() => undefined));
    const { container } = wrap(<SkillsPage />);
    expect(container.querySelector(".animate-spin")).toBeTruthy();
  });

  it("error shows a quiet line, not the raw error", async () => {
    transport.getSkills.mockRejectedValue(new Error("boom 500"));
    wrap(<SkillsPage />);
    await waitFor(() => screen.getByText(/Couldn't load skills/));
    expect(screen.queryByText(/boom 500/)).toBeNull();
  });

  it("empty → (no skills installed)", async () => {
    transport.getSkills.mockResolvedValue({ skills: [] });
    wrap(<SkillsPage />);
    await waitFor(() => screen.getByText(/no skills installed/));
  });

  it("renders skill names and enablement without source labels", async () => {
    transport.getSkills.mockResolvedValue(SKILLS);
    wrap(<SkillsPage />);
    await waitFor(() => screen.getByText("alpha"));
    for (const n of ["alpha", "beta", "gamma", "stray"]) {
      expect(screen.getByText(n)).toBeTruthy();
    }
    expect(screen.queryByText("Core")).toBeNull();
    expect(screen.queryByText("Plugin")).toBeNull();
    expect(screen.queryByText("Machine")).toBeNull();
    expect(screen.queryByText("Untracked")).toBeNull();
    const toggles = screen.getAllByRole("switch");
    expect(toggles.length).toBe(4);
    expect(toggles[0].getAttribute("data-state")).toBe("checked");
    expect(toggles[2].getAttribute("data-state")).toBe("unchecked");
    expect(toggles[3].hasAttribute("disabled")).toBe(true);
  });
});
