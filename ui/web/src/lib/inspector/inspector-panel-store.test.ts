// meiva:note
// @vitest-environment happy-dom

import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { useStore } from "../state/store";
import { useInspectorHours } from "./inspector-panel-store";

beforeEach(() => {
  useStore.setState({ inspectorHours: 24 });
});

afterEach(() => {
  useStore.setState({ inspectorHours: 24 });
});

describe("useInspectorHours", () => {
  it("defaults to 24h and updates the shared client selection", () => {
    const { result } = renderHook(() => useInspectorHours());
    expect(result.current.inspectorHours).toBe(24);
    act(() => result.current.setInspectorHours(1));
    expect(result.current.inspectorHours).toBe(1);
    expect(useStore.getState().inspectorHours).toBe(1);
  });
});
