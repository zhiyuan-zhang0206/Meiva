import { act, cleanup, fireEvent, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { useStore } from "@/lib/state/store";
import { renderWithBrowser } from "@/test-support/render";

import DisplayPanel from "./display-panel";

afterEach(() => {
  cleanup();
  act(() => useStore.getState().setShowHiddenLiveAgents(false));
});

describe("DisplayPanel", () => {
  it("toggles whether hidden live agents show in the sidebar", () => {
    renderWithBrowser(<DisplayPanel />);
    const toggle = screen.getByRole("switch", { name: "Show hidden agents" });
    expect(toggle.getAttribute("aria-checked")).toBe("false");
    fireEvent.click(toggle);
    expect(useStore.getState().showHiddenLiveAgents).toBe(true);
    expect(toggle.getAttribute("aria-checked")).toBe("true");
  });
});
