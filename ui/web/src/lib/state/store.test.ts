import { act } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useStore } from "./store";

/** Reset the store to a fresh UI state — avoids cross-test contamination. */
function resetStore(): void {
  useStore.setState({
    activeId: null,
    composerFocusToken: 0,
    mobileSidebarOpen: false,
    inspectorHours: 24,
    toast: null,
    searchQuery: "",
  });
}

beforeEach(() => {
  resetStore();
});

afterEach(() => {
  vi.useRealTimers();
});

describe("showToast", () => {
  it("consecutive showToast: the later toast resets the dismiss timer (the first timer must not fire early and clear the newer toast)", () => {
    vi.useFakeTimers();
    act(() => useStore.getState().showToast("first"));
    expect(useStore.getState().toast).toBe("first");
    act(() => useStore.getState().showToast("second"));
    expect(useStore.getState().toast).toBe("second");

    // 2999ms after the SECOND toast: still up (the old timer was cleared).
    act(() => {
      vi.advanceTimersByTime(2999);
    });
    expect(useStore.getState().toast).toBe("second");
    // At 3000ms → cleared.
    act(() => {
      vi.advanceTimersByTime(1);
    });
    expect(useStore.getState().toast).toBeNull();
  });
});

describe("openNewAgent", () => {
  it("shows New Agent in place of the selected conversation", () => {
    act(() => useStore.getState().setActiveId(9002));
    act(() => useStore.getState().openNewAgent());
    expect(useStore.getState()).toMatchObject({ activeId: null, creatingAgent: true });
  });

  it("is left by selecting an agent", () => {
    act(() => useStore.getState().openNewAgent());
    act(() => useStore.getState().setActiveId(42));
    expect(useStore.getState()).toMatchObject({ activeId: 42, creatingAgent: false });
  });
});

// agents / pendingActions / pendingSpawnCount / forkPending used to be
// mirrored in this store via setAgents / setPendingActions / etc. They
// were removed: server state lives in TanStack Query, lifecycle pending
// is derived from mutation isPending inside useAgents, and SpawningRow
// reads pendingSpawnCount through useAgents → props. No store coverage
// needed for those fields anymore.
