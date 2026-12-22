import { cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { HeaderBar } from "@/components/shell/header-bar";
import type { CreateAgentOptionsSnapshot, CreateAgentResult } from "@/lib/contracts/types";
import { resetTransport, transport } from "@/lib/transport/tests/fake-api";
import { renderWithProviders } from "@/test-support/render";

import { NewAgentView } from "./index";

afterEach(cleanup);
beforeEach(() => {
  resetTransport();
  vi.clearAllMocks();
});

const OPTIONS: CreateAgentOptionsSnapshot = {
  unavailable_hosts: ["offline-box"],
  machines: [
    {
      node: "office-mini",
      local: true,
      state: "responding",
      harnesses: [
        { harness: "meiva", launchable: false, reason: "Model catalog could not be read", models: [] },
        {
          harness: "claude_code",
          launchable: true,
          models: [
            { id: "claude-sonnet-4-6", reasoning_effort_options: ["low", "medium", "high"], reasoning_effort_default: "medium" },
            { id: "claude-haiku-4-5", reasoning_effort_options: [], reasoning_effort_default: null },
          ],
        },
        {
          harness: "codex",
          launchable: true,
          models: [
            { id: "gpt-5.4", reasoning_effort_options: ["low", "high", "ultra"], reasoning_effort_default: "high" },
          ],
        },
        { harness: "antigravity", launchable: false, reason: "Not signed in", models: [] },
      ],
    },
    {
      node: "remote-mac",
      local: false,
      state: "responding",
      harnesses: [
        { harness: "claude_code", launchable: false, reason: "Not configured on this host", models: [] },
        {
          harness: "antigravity",
          launchable: true,
          models: [
            { id: "gemini-3-pro", reasoning_effort_options: ["low", "high"], reasoning_effort_default: "high" },
          ],
        },
      ],
    },
    {
      node: "offline-box",
      local: false,
      state: "unavailable",
      harnesses: [],
      error: "Host is unreachable",
    },
  ],
};

const CREATED: CreateAgentResult = {
  agent: "0190a000-0000-7000-8000-000000000999",
  alias: 999,
  node: "remote-mac",
  harness: "antigravity",
  model: "gemini-3-pro",
  reasoning_effort: "low",
  label: "Reviewer",
};

function renderView(onCreated = vi.fn()) {
  return {
    onCreated,
    ...renderWithProviders(
      <NewAgentView
        HeaderBar={HeaderBar}
        onOpenSidebar={vi.fn()}
        onCreated={onCreated}
      />,
    ),
  };
}

describe("NewAgentView", () => {
  it("renders a minimalist New Agent header, no Composer, and direct 1-click inline selectors", async () => {
    transport.agentCreation.options.mockResolvedValue(OPTIONS);
    renderView();

    const header = screen.getByRole("banner");
    expect(header.textContent).toBe("New Agent");
    expect(screen.queryByRole("textbox", { name: /message/i })).toBeNull();
    expect(screen.queryByRole("combobox")).toBeNull();

    const machines = await screen.findByRole("group", { name: "Machine" });
    expect(within(machines).getByRole("button", { name: "office-mini" }).getAttribute("aria-pressed")).toBe("true");
    expect(within(machines).getByRole("button", { name: "offline-box" })).toHaveProperty("disabled", true);
    expect(within(machines).getByRole("button", { name: "offline-box" }).getAttribute("title")).toBe("Host is unreachable");

    const harnesses = screen.getByRole("group", { name: "Harness" });
    expect(within(harnesses).getByRole("button", { name: "Meiva" })).toHaveProperty("disabled", true);
    expect(within(harnesses).getByRole("button", { name: "Claude Code" }).getAttribute("aria-pressed")).toBe("true");
    expect(within(harnesses).getByRole("button", { name: "Antigravity" })).toHaveProperty("disabled", true);
    expect(within(harnesses).getByRole("button", { name: "Antigravity" }).getAttribute("title")).toBe("Not signed in");

    const models = screen.getByRole("group", { name: "Model" });
    expect(within(models).getByRole("button", { name: "Claude Sonnet 4.6" }).getAttribute("aria-pressed")).toBe("true");

    const efforts = screen.getByRole("group", { name: "Effort" });
    expect(within(efforts).getByRole("button", { name: "Medium" }).getAttribute("aria-pressed")).toBe("true");
  });

  it("reconciles harness, model, and effort across clicks and handles models without effort options", async () => {
    transport.agentCreation.options.mockResolvedValue(OPTIONS);
    renderView();

    await screen.findByRole("group", { name: "Machine" });

    // Switching to a model with no effort options clears Effort gracefully.
    fireEvent.click(within(screen.getByRole("group", { name: "Model" })).getByRole("button", { name: "Claude Haiku 4.5" }));
    expect(screen.getByText("Not configurable")).toBeTruthy();

    // Switching to Codex falls back to Codex's model and default effort.
    fireEvent.click(within(screen.getByRole("group", { name: "Harness" })).getByRole("button", { name: "Codex" }));
    expect(within(screen.getByRole("group", { name: "Model" })).getByRole("button", { name: "GPT 5.4" }).getAttribute("aria-pressed")).toBe("true");
    expect(within(screen.getByRole("group", { name: "Effort" })).getByRole("button", { name: "High" }).getAttribute("aria-pressed")).toBe("true");

    // Switching machines reconciles to the first launchable harness/model/effort on that machine.
    fireEvent.click(within(screen.getByRole("group", { name: "Machine" })).getByRole("button", { name: "remote-mac" }));
    expect(within(screen.getByRole("group", { name: "Harness" })).getByRole("button", { name: "Antigravity" }).getAttribute("aria-pressed")).toBe("true");
    expect(within(screen.getByRole("group", { name: "Model" })).getByRole("button", { name: "Gemini 3 Pro" }).getAttribute("aria-pressed")).toBe("true");
    expect(within(screen.getByRole("group", { name: "Effort" })).getByRole("button", { name: "High" }).getAttribute("aria-pressed")).toBe("true");
  });

  it("submits exact payload with Enter or Create click, validates label, and navigates on success", async () => {
    transport.agentCreation.options.mockResolvedValue(OPTIONS);
    let resolveCreate!: (value: CreateAgentResult) => void;
    const createMock = vi.fn(() => new Promise<CreateAgentResult>((resolve) => {
      resolveCreate = resolve;
    }));
    transport.agentCreation.create.mockImplementation(createMock);
    const { onCreated } = renderView();

    await screen.findByRole("group", { name: "Machine" });
    fireEvent.click(within(screen.getByRole("group", { name: "Machine" })).getByRole("button", { name: "remote-mac" }));
    fireEvent.click(within(screen.getByRole("group", { name: "Effort" })).getByRole("button", { name: "Low" }));

    const labelInput = screen.getByLabelText("Label");
    expect(labelInput.getAttribute("placeholder")).toBe("Optional");

    // Invalid control character disables submit and explains why.
    fireEvent.change(labelInput, { target: { value: "bad\u0007label" } });
    expect(screen.getByRole("alert").textContent).toContain("control characters");
    expect(screen.getByTestId("new-agent-submit")).toHaveProperty("disabled", true);

    fireEvent.change(labelInput, { target: { value: "  Reviewer  " } });
    expect(screen.queryByRole("alert")).toBeNull();

    fireEvent.submit(labelInput.closest("form")!);
    await waitFor(() => {
      expect(createMock).toHaveBeenCalledWith({
        machine: "remote-mac",
        harness: "antigravity",
        model: "gemini-3-pro",
        reasoning_effort: "low",
        label: "Reviewer",
      });
    });
    expect(screen.getByTestId("new-agent-submit").textContent).toContain("Creating…");
    expect(screen.getByTestId("new-agent-submit")).toHaveProperty("disabled", true);

    resolveCreate(CREATED);
    await waitFor(() => {
      expect(onCreated).toHaveBeenCalledWith(CREATED);
    });
  });

  it("keeps form selections intact when creation fails and lets the user retry options load", async () => {
    transport.agentCreation.options
      .mockRejectedValueOnce(new Error("boom"))
      .mockResolvedValueOnce(OPTIONS);
    transport.agentCreation.create.mockRejectedValueOnce(new Error("Not signed in"));

    renderView();

    const retry = await screen.findByRole("button", { name: "Retry" });
    fireEvent.click(retry);

    await screen.findByRole("group", { name: "Machine" });
    fireEvent.click(within(screen.getByRole("group", { name: "Harness" })).getByRole("button", { name: "Codex" }));
    fireEvent.change(screen.getByLabelText("Label"), { target: { value: "Keep me" } });
    fireEvent.click(screen.getByTestId("new-agent-submit"));

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("Not signed in");
    expect(within(screen.getByRole("group", { name: "Harness" })).getByRole("button", { name: "Codex" }).getAttribute("aria-pressed")).toBe("true");
    expect(screen.getByLabelText<HTMLInputElement>("Label").value).toBe("Keep me");
  });

  it("creates an Agent on the built-in Meiva harness from its model catalog", async () => {
    const meivaOptions: CreateAgentOptionsSnapshot = {
      unavailable_hosts: [],
      machines: [
        {
          node: "office-mini",
          local: true,
          state: "responding",
          harnesses: [
            {
              harness: "meiva",
              launchable: true,
              models: [
                { id: "claude-opus-5-5", reasoning_effort_options: ["low", "medium", "high", "xhigh", "max"], reasoning_effort_default: "medium" },
                { id: "gpt-6.2-sol", reasoning_effort_options: ["low", "medium", "high", "xhigh", "max"], reasoning_effort_default: "medium" },
              ],
            },
            { harness: "claude_code", launchable: false, reason: "Not signed in", models: [] },
          ],
        },
      ],
    };
    transport.agentCreation.options.mockResolvedValue(meivaOptions);
    const createMock = vi.fn(() => Promise.resolve({ ...CREATED, node: "office-mini", harness: "meiva" as const }));
    transport.agentCreation.create.mockImplementation(createMock);
    renderView();

    const harnesses = await screen.findByRole("group", { name: "Harness" });
    expect(within(harnesses).getByRole("button", { name: "Meiva" }).getAttribute("aria-pressed")).toBe("true");
    expect(within(screen.getByRole("group", { name: "Effort" })).getByRole("button", { name: "Medium" }).getAttribute("aria-pressed")).toBe("true");

    const models = screen.getByRole("group", { name: "Model" });
    const sol = within(models).getAllByRole("button")[1];
    fireEvent.click(sol);
    fireEvent.click(within(screen.getByRole("group", { name: "Effort" })).getByRole("button", { name: "High" }));
    fireEvent.click(screen.getByTestId("new-agent-submit"));

    await waitFor(() => {
      expect(createMock).toHaveBeenCalledWith({
        machine: "office-mini",
        harness: "meiva",
        model: "gpt-6.2-sol",
        reasoning_effort: "high",
        label: "",
      });
    });
  });

  describe("models whose credential the machine does not have", () => {
    const model = (id: string, missing: string | null) => ({
      id, reasoning_effort_options: [], reasoning_effort_default: null, missing_credential: missing,
    });
    const machine = (node: string, missing: { claude: string | null; gpt: string | null }) => ({
      node,
      local: node === "office-mini",
      state: "responding" as const,
      harnesses: [{
        harness: "meiva" as const,
        launchable: true,
        models: [
          model("claude-opus-5-5", missing.claude),
          model("gpt-6.2-sol", missing.gpt),
          model("claude-haiku-4-5", missing.claude),
        ],
      }],
    });
    const pressed = () => within(screen.getByRole("group", { name: "Model" }))
      .getAllByRole("button").filter((row) => row.getAttribute("aria-pressed") === "true").map((row) => row.title);
    const choose = (node: string) => {
      fireEvent.click(within(screen.getByRole("group", { name: "Machine" })).getByRole("button", { name: node }));
    };

    beforeEach(() => {
      transport.agentCreation.options.mockResolvedValue({
        unavailable_hosts: [],
        machines: [
          machine("office-mini", { claude: "ANTHROPIC_API_KEY", gpt: null }),
          machine("claude-box", { claude: null, gpt: "OPENAI_API_KEY" }),
          machine("bare-box", { claude: "ANTHROPIC_API_KEY", gpt: "OPENAI_API_KEY" }),
        ],
      });
    });

    it("puts usable models first and lists the others, disabled, under their credential", async () => {
      renderView();
      const models = await screen.findByRole("group", { name: "Model" });
      expect(within(models).getAllByRole("button").map((row) => row.title))
        .toEqual(["gpt-6.2-sol", "claude-opus-5-5", "claude-haiku-4-5"]);
      expect(pressed()).toEqual(["gpt-6.2-sol"]);
      const missing = within(models).getByRole("group", { name: "No ANTHROPIC_API_KEY" });
      const opus = within(missing).getAllByRole("button")[0];
      expect(opus).toHaveProperty("disabled", true);
      fireEvent.click(opus);
      expect(pressed()).toEqual(["gpt-6.2-sol"]);
    });

    it("works the selection out again for the machine that is chosen", async () => {
      renderView();
      await screen.findByRole("group", { name: "Model" });
      choose("claude-box");
      expect(pressed()).toEqual(["claude-opus-5-5"]);
      expect(screen.queryByRole("group", { name: "No ANTHROPIC_API_KEY" })).toBeNull();
      expect(screen.getByRole("group", { name: "No OPENAI_API_KEY" })).toBeTruthy();
    });

    it("cannot create without any usable model and says why", async () => {
      renderView();
      await screen.findByRole("group", { name: "Model" });
      choose("bare-box");
      expect(pressed()).toEqual([]);
      expect(screen.getByTestId("new-agent-submit")).toHaveProperty("disabled", true);
      const reason = /Machine bare-box has no credential for any of these models/;
      expect(screen.getByText(reason)).toBeTruthy();
      choose("office-mini");
      expect(screen.getByTestId("new-agent-submit")).toHaveProperty("disabled", false);
      expect(screen.queryByText(reason)).toBeNull();
    });
  });
});
