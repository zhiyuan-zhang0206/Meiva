import { describe, expect, it } from "vitest";

import { timelinePath } from "./timeline-routes";

describe("timeline routes", () => {
  it("getTimeline has no query by default", () => {
    expect(timelinePath(22)).toBe("/api/agents/22/timeline");
  });

  it("getTimeline forwards limit + before query params", () => {
    expect(timelinePath(22, { limit: 100, before: "12.0" })).toBe("/api/agents/22/timeline?limit=100&before=12.0");
  });
});
