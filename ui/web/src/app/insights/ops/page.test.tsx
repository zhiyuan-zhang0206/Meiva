import { describe, expect, it, vi } from "vitest";

import { OpsRedirectView } from "./page";

describe("OpsRedirect", () => {
  it("forwards /insights/ops to /insights (Settings -> Status)", () => {
    const redirect = vi.fn();
    OpsRedirectView({ redirect });
    expect(redirect).toHaveBeenCalledWith("/insights");
  });
});
