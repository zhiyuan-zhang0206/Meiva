// meiva:link ui/web/src/docs/frontend-components/timeline-view/stream-reveal.md

import { describe, expect, it } from "vitest";

import { edgeFadeCss } from "./edge-fade";

describe("edge fade", () => {
  it("never resolves the highlight colour through currentColor (black in ::highlight, invisible in dark mode)", () => {
    expect(edgeFadeCss()).not.toMatch(/currentcolor/i);
    expect(edgeFadeCss()).toContain("var(--stream-edge-color, var(--foreground))");
  });
});
