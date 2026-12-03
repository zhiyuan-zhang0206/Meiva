import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { renderWithBrowser } from "@/test-support/render";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import DisplaySettingsPage from "./page";

import { resetTransport, transport } from "@/test-support/fake-api";
beforeEach(() => {
  resetTransport();
});

function renderPage() {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const view = renderWithBrowser(
    <QueryClientProvider client={qc}>
      <DisplaySettingsPage />
    </QueryClientProvider>,
  );
  return { ...view, queryClient: qc };
}

afterEach(cleanup);

beforeEach(() => {
  vi.clearAllMocks();
  transport.getSettings.mockResolvedValue({ settings: [] });
  transport.getModels.mockResolvedValue({ providers: {}, models: {}, default: "" });
});

describe("DisplaySettingsPage models, themes, language, and colors", () => {
  it("groups the model picker toggles by provider with a header per group", async () => {
    transport.getModels.mockResolvedValue({
      providers: {
        deepseek: ["deepseek-v4-pro"],
        claude: ["claude-sonnet-5", "claude-haiku-4-5-20251001"],
      },
      models: {},
      default: "deepseek-v4-pro",
    });
    renderPage();

    await waitFor(() => {
      expect(screen.getByText("DeepSeek V4 Pro")).toBeTruthy();
    });
    expect(screen.getByText("DeepSeek")).toBeTruthy();
    expect(screen.getByText("Claude")).toBeTruthy();
    expect(screen.getByText("Claude Sonnet 5")).toBeTruthy();
    expect(screen.getByText("Claude Haiku 4.5 20251001")).toBeTruthy();
  });

  it("writes the provider switch to models.hidden_providers and the model switch to models.hidden", async () => {
    transport.getModels.mockResolvedValue({
      providers: { claude: ["claude-opus-5-5", "claude-sonnet-5-5"] },
      models: {},
      default: "claude-opus-5-5",
    });
    renderPage();

    fireEvent.click(await screen.findByRole("switch", { name: "Claude" }));
    await waitFor(() => {
      expect(transport.putSetting).toHaveBeenCalledWith("models.hidden_providers", ["claude"]);
    });

    fireEvent.click(screen.getByRole("switch", { name: "Claude Opus 5.5" }));
    await waitFor(() => {
      expect(transport.putSetting).toHaveBeenCalledWith("models.hidden", ["claude-opus-5-5"]);
    });
  });

  it("drops a superseded model instead of showing a switch that changes nothing", async () => {
    transport.getModels.mockResolvedValue({
      providers: { deepseek: ["deepseek-v4-pro", "deepseek-flash"] },
      models: {
        "deepseek-v4-pro": {
          provider: "deepseek",
          context_window: 128_000,
          harnesses: ["meiva"],
          superseded_by: "deepseek-flash",
        },
        "deepseek-flash": {
          provider: "deepseek",
          context_window: 128_000,
          harnesses: ["meiva"],
          superseded_by: null,
        },
      },
      default: "deepseek-flash",
    });
    renderPage();

    await screen.findByLabelText<HTMLButtonElement>("DeepSeek Flash");
    expect(screen.queryByLabelText("DeepSeek V4 Pro")).toBeNull();
    expect(screen.queryByText(/superseded by/)).toBeNull();
    expect(screen.getByLabelText<HTMLButtonElement>("DeepSeek Flash").disabled).toBe(false);
  });

  it("renders the Appearance options (System, Light, Dark) defaulting to System", async () => {
    renderPage();

    await waitFor(() => {
      expect(screen.getByText("Appearance")).toBeTruthy();
    });
    const systemRadio = screen.getByLabelText("System") as unknown as HTMLInputElement;
    const lightRadio = screen.getByLabelText("Light") as unknown as HTMLInputElement;
    const darkRadio = screen.getByLabelText("Dark") as unknown as HTMLInputElement;
    expect(systemRadio.checked).toBe(true);
    expect(lightRadio.checked).toBe(false);
    expect(darkRadio.checked).toBe(false);

    fireEvent.click(darkRadio);
    await waitFor(() => {
      expect(transport.putSetting).toHaveBeenCalledWith("display.theme", "dark");
    });
  });
});
