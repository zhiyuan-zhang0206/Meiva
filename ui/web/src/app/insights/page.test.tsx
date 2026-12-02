import { cleanup, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useStore } from "@/lib/state/store";
import { renderWithBrowser } from "@/test-support/render";

import { InsightsRedirectView } from "./page";

beforeEach(() => {
  useStore.setState({
    settingsModal: { open: false, anchor: "config", scheduleId: null },
  });
});

afterEach(cleanup);

describe("/insights compatibility redirect", () => {
  it("opens the Settings modal on Status and replaces to /", async () => {
    const replace = vi.fn();
    renderWithBrowser(<InsightsRedirectView replace={replace} />);
    await waitFor(() => expect(replace).toHaveBeenCalledWith("/"));
    expect(useStore.getState().settingsModal).toEqual({
      open: true,
      anchor: "status",
      scheduleId: null,
    });
  });
});
