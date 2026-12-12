import { render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { describe, expect, it } from "vitest";

import { MessagesProvider } from "@/i18n/messages-provider";
import { WallClockProvider } from "@/lib/transport/transport-context";

import { TimelineFreshnessStatus } from "./freshness";

const now = "2026-12-12T07:00:00Z";
const sourceAt = "2026-12-12T06:52:00Z";
const watermark = { cursor: "37", sourceAt };

function Providers({ children }: { children: ReactNode }) {
  return (
    <WallClockProvider wallNow={() => Date.parse(now)}>
      <MessagesProvider>{children}</MessagesProvider>
    </WallClockProvider>
  );
}

describe("TimelineFreshnessStatus", () => {
  it("keeps live execution visible while provider activity is ahead of the timeline", () => {
    render(<TimelineFreshnessStatus freshness={{
      execution: { status: "running", evidence: "live", observedAt: now },
      index: { status: "behind", watermark },
      providerActivityAt: now,
    }} />, { wrapper: Providers });

    expect(screen.getByRole("status").textContent).toContain("Running");
    expect(screen.getByText("Timeline behind")).toBeTruthy();
    expect(screen.getByText("Indexed through 8m ago").getAttribute("datetime")).toBe(sourceAt);
    expect(screen.getByText("Provider activity just now")).toBeTruthy();
  });

  it("qualifies the last observation while retaining the readable index during a partition", () => {
    render(<TimelineFreshnessStatus freshness={{
      execution: { status: "running", evidence: "last_known", observedAt: sourceAt },
      index: { status: "owner_unreachable", watermark },
      providerActivityAt: null,
    }} />, { wrapper: Providers });

    expect(screen.getByText("Last seen running")).toBeTruthy();
    expect(screen.getByText("Runner unreachable")).toBeTruthy();
    expect(screen.getByText("Indexed through 8m ago")).toBeTruthy();
    expect(screen.queryByText(/Provider activity/)).toBeNull();
  });

  it("shows unknown execution and freshness before the first snapshot", () => {
    render(<TimelineFreshnessStatus freshness={{
      execution: null,
      index: { status: "unknown", watermark: null },
      providerActivityAt: null,
    }} />, { wrapper: Providers });

    expect(screen.getByText("Agent status unknown")).toBeTruthy();
    expect(screen.getByText("Timeline freshness unknown")).toBeTruthy();
    expect(screen.getByText("No timeline data received yet")).toBeTruthy();
  });
});
