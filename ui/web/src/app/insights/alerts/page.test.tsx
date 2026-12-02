import { describe, expect, it, vi } from "vitest";

import { AlertsRedirectView } from "./page";

const redirect = vi.fn();

describe("AlertsRedirect", () => {
  it("forwards the old alert deep link to /insights (Settings -> Status)", () => {
    AlertsRedirectView({ redirect });

    expect(redirect).toHaveBeenCalledWith("/insights");
  });
});
