import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { useNow } from "./use-now";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("useNow", () => {
  it("starts at the wall clock it is given", () => {
    vi.useFakeTimers();
    const { result } = renderHook(() => useNow(1_000, () => 1_000_000));
    expect(result.current.getTime()).toBe(1_000_000);
  });

  it("reads the wall clock on every tick, so a throttled tab catches up in one tick", () => {
    vi.useFakeTimers();
    let wall = 1_000_000;
    const readWall = () => wall;
    const { result } = renderHook(() => useNow(1_000, readWall));

    wall += 60_000;
    act(() => {
      vi.advanceTimersByTime(1_000);
    });

    expect(result.current.getTime()).toBe(1_060_000);
  });

  it("stops ticking when the component unmounts", () => {
    vi.useFakeTimers();
    let wall = 1_000_000;
    const readWall = () => wall;
    const { result, unmount } = renderHook(() => useNow(1_000, readWall));
    unmount();

    wall += 5_000;
    act(() => {
      vi.advanceTimersByTime(5_000);
    });

    expect(result.current.getTime()).toBe(1_000_000);
  });

  it("shares one interval across subscribers for the same page clock and interval", () => {
    vi.useFakeTimers();
    let wall = 1_000_000;
    let reads = 0;
    const readWall = () => {
      reads += 1;
      return wall;
    };
    const first = renderHook(() => useNow(1_000, readWall));
    const second = renderHook(() => useNow(1_000, readWall));

    reads = 0;
    wall += 60_000;
    act(() => {
      vi.advanceTimersByTime(1_000);
    });
    expect(reads).toBe(1);
    expect(first.result.current.getTime()).toBe(1_060_000);
    expect(second.result.current.getTime()).toBe(1_060_000);

    first.unmount();
    reads = 0;
    wall += 1_000;
    act(() => {
      vi.advanceTimersByTime(1_000);
    });
    expect(reads).toBe(1);
    expect(second.result.current.getTime()).toBe(1_061_000);
  });
});
