import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { NestDialog } from "../nest-dialog";

afterEach(cleanup);

it("nests under the Agent the arrow keys reached, not on the Enter that ends an IME composition", () => {
  // The picker lists the highest alias first.
  const [moved, second, first] = [1, 2, 3].map((n) => ({
    agent: `0190a000-0000-7000-8000-00000000000${n}` as const,
    alias: String(n),
  }));
  const onPick = vi.fn();
  render(<NestDialog link={moved} agents={[moved, first, second]} onPick={onPick} onClose={vi.fn()} />);
  const search = screen.getByRole("combobox", { name: "Search agent" });

  fireEvent.keyDown(search, { key: "ArrowDown" });
  fireEvent.keyDown(search, { key: "Enter", isComposing: true });
  expect(onPick).not.toHaveBeenCalled();
  fireEvent.keyDown(search, { key: "Enter" });
  expect(onPick).toHaveBeenCalledExactlyOnceWith(second.agent);
});
