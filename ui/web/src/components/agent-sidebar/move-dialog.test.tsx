// @vitest-environment happy-dom
import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { resetTransport, transport } from "@/lib/transport/tests/fake-api";
import { renderWithProviders } from "@/test-support/render";

import { MoveDialog } from "./move-dialog";

const AGENT = "0190a000-0000-7000-8000-00000000f00d";

async function askToMove(onClose: () => void) {
  transport.agentCreation.options.mockResolvedValue({
    machines: [
      { node: "alpha", local: true, state: "responding", harnesses: [] },
      { node: "beta", local: false, state: "responding", harnesses: [] },
    ],
  });
  renderWithProviders(<MoveDialog link={{ agent: AGENT, node: "alpha" }} onClose={onClose} />);
  fireEvent.click(await screen.findByRole("button", { name: "beta" }));
  fireEvent.change(screen.getByRole("textbox"), { target: { value: "why" } });
  fireEvent.click(screen.getByRole("button", { name: "Move" }));
}

describe("MoveDialog", () => {
  beforeEach(resetTransport);
  afterEach(cleanup);

  it("asks the Host to move the agent and closes when it has", async () => {
    transport.moveAgent.mockResolvedValue(undefined);
    const onClose = vi.fn();
    await askToMove(onClose);
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(transport.moveAgent.mock.calls[0]?.slice(0, 2)).toEqual([AGENT, { to: "beta", message: "why" }]);
  });

  it("shows why a move was refused and stays open", async () => {
    transport.moveAgent.mockImplementation(() => { throw new Error("the Agent shares its workspace"); });
    const onClose = vi.fn();
    await askToMove(onClose);
    expect((await screen.findByRole("alert")).textContent).toBe("the Agent shares its workspace");
    expect(onClose).not.toHaveBeenCalled();
  });
});
