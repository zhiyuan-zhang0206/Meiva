import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { TimelineHandoff } from "./timeline-handoff";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

it("releases the prior timeline at 300 ms even while prewarming continues", () => {
  vi.useFakeTimers();
  const { rerender } = render(
    <TimelineHandoff agentId={1} ready prewarming={false}>
      <p>Prior conversation</p>
    </TimelineHandoff>,
  );
  rerender(
    <TimelineHandoff agentId={2} ready={false} prewarming>
      <p>Loading conversation</p>
    </TimelineHandoff>,
  );

  act(() => { vi.advanceTimersByTime(299); });
  expect(screen.getByText("Prior conversation").closest("[inert]")).not.toBeNull();
  expect(screen.queryByText("Loading conversation")).toBeNull();
  act(() => { vi.advanceTimersByTime(1); });
  expect(screen.queryByText("Prior conversation")).toBeNull();
  expect(screen.getByText("Loading conversation").closest("[inert]")).toBeNull();
});
