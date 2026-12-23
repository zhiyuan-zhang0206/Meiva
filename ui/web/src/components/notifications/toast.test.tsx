"use client";

// ToastHost — the root-level toast renderer: mounted in
// Providers so error toasts reach the user on EVERY route, not just Home,
// and announced via role="alert" (a11y: errors visible to every perception
// channel).

import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ToastHost } from "./toast";
import { useStore } from "@/lib/state/store";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  act(() => useStore.setState({ toast: null }));
});

describe("ToastHost", () => {
  it("renders the store toast with role=alert", () => {
    vi.useFakeTimers();
    render(<ToastHost />);
    act(() => useStore.getState().showToast("Save failed: 500"));
    const alert = screen.getByRole("alert");
    expect(alert.textContent).toBe("Save failed: 500");
  });

  it("announces and invokes an undo action once", () => {
    vi.useFakeTimers();
    render(<ToastHost />);
    const undo = vi.fn();
    act(() => useStore.getState().showToast("Agent #7 hidden", { label: "Undo", run: undo }));
    expect(screen.getByRole("status").textContent).toBe("Agent #7 hidden");
    fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    expect(undo).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("status")).toBeNull();
  });
});
