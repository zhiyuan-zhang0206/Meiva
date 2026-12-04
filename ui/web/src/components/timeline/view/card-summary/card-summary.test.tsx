import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent } from "@testing-library/react";
import { render } from "@/lib/transport/tests/wall-clock-render";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { BackendTimelineItem } from "@/lib/contracts/types";

import { CardHeader, messageCardConfig } from "../../card";
import { LiveClockGate, resetClockWarningsForTest, ServerClockOffset } from "../../model/reasoning-clock";

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  resetClockWarningsForTest();
});

const T0 = "2026-12-04T05:00:00.000Z";
const T0_MS = Date.parse(T0);
const at = (offsetMs: number) => new Date(T0_MS + offsetMs).toISOString();

function item(
  kind: BackendTimelineItem["kind"],
  overrides: Partial<BackendTimelineItem> = {},
): BackendTimelineItem {
  return {
    item_id: "0.0",
    kind,
    source: null,
    payload: "",
    created_at: T0,
    inbound_id: null,
    show_timestamp: true,
    ...overrides,
  };
}

const noop = vi.fn();

function renderWithQuery(ui: React.ReactElement, overrides: Record<string, unknown> = {}) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  qc.setQueryData(["user-settings"], {
    "display.show_timestamp_weekday": true,
    ...overrides,
  });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

describe("CardHeader rich summaries", () => {
  it("renders rich summary for agent_reasoning with server started_at / ended_at", () => {
    const rItem = item("agent_reasoning", {
      payload: "thinking...",
      started_at: T0,
      ended_at: at(8_000),
    });
    const cfg = messageCardConfig(rItem)!;
    const { container } = renderWithQuery(
      <CardHeader item={rItem} config={cfg} expanded={false} onToggle={noop} />,
    );
    expect(container.textContent).toContain("Thought for 8s");
  });

  it("reasoning with reasoning_tokens omits the token count", () => {
    const rItem = item("agent_reasoning", {
      payload: "x",
      started_at: T0,
      ended_at: at(5_000),
      reasoning_tokens: 1500,
    });
    const cfg = messageCardConfig(rItem)!;
    const { container } = renderWithQuery(
      <CardHeader item={rItem} config={cfg} expanded={false} onToggle={noop} />,
    );
    expect(container.textContent).toContain("Thought for 5s");
    expect(container.textContent).not.toContain("tokens");
  });

  it("reasoning with partial=true and started_at renders live 'Thinking for' shifted by ServerClockOffset", () => {
    vi.useFakeTimers();
    vi.setSystemTime(T0_MS + 1_000);
    const rItem = item("agent_reasoning", {
      payload: "t",
      partial: true,
      started_at: T0,
      ended_at: null,
    });
    const cfg = messageCardConfig(rItem)!;
    const { container } = renderWithQuery(
      <ServerClockOffset.Provider value={2_000}>
        <CardHeader item={rItem} config={cfg} expanded={false} onToggle={noop} />
      </ServerClockOffset.Provider>,
    );
    expect(container.textContent).toContain("Thinking for 3s");
  });

  it("completed reasoning (partial=false) missing ended_at never ticks and warns once", () => {
    vi.useFakeTimers();
    vi.setSystemTime(T0_MS + 5_000);
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const rItem = item("agent_reasoning", {
      item_id: "done-no-end",
      payload: "t",
      partial: false,
      started_at: T0,
      ended_at: null,
    });
    const cfg = messageCardConfig(rItem)!;
    const { container } = renderWithQuery(
      <CardHeader item={rItem} config={cfg} expanded={false} onToggle={noop} />,
    );
    expect(container.textContent).toBe("Thinking");
    expect(container.textContent).not.toContain("Thinking for");
    expect(warn).toHaveBeenCalledTimes(1);
  });

  it("historical untimed reasoning (started_at=null, ended_at=null) renders bare 'Thinking' without warning", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const rItem = item("agent_reasoning", { payload: "old", started_at: null, ended_at: null });
    const cfg = messageCardConfig(rItem)!;
    const { container } = renderWithQuery(
      <CardHeader item={rItem} config={cfg} expanded={false} onToggle={noop} />,
    );
    expect(container.textContent).toContain("Thinking");
    expect(warn).not.toHaveBeenCalled();
  });

  it("agent_code with SDK calls shows method names", () => {
    const cItem = item("agent_code", {
      payload: "meiva.files.read('x')",
      sdk_calls: [
        { method: "files.read", count: 2 },
        { method: "shell.run", count: 1 },
      ],
    });
    const cfg = messageCardConfig(cItem)!;
    const { container } = renderWithQuery(
      <CardHeader item={cItem} config={cfg} expanded={false} onToggle={noop} />,
    );
    expect(container.textContent).toContain("files.read");
    expect(container.textContent).toContain("× 2");
    expect(container.textContent).toContain("shell.run");
  });

  it("agent_code header keeps SDK chips in namespace and count order", () => {
    const cItem = item("agent_code", {
      sdk_calls: [
        { method: "shell.run", count: 10 },
        { method: "files.write", count: 1 },
        { method: "agents.spawn", count: 1 },
        { method: "files.read", count: 2 },
      ],
    });
    const { container } = renderWithQuery(
      <CardHeader item={cItem} config={messageCardConfig(cItem)!} expanded={false} onToggle={noop} />,
    );
    const methods = Array.from(container.querySelectorAll('span[class="text-foreground/80"]'))
      .map((chip) => chip.textContent);
    expect(methods).toEqual(["agents.spawn", "files.read", "files.write", "shell.run"]);
  });

  it("agent_code streaming (partial=true, started_at set) → live 'Writing code for'", () => {
    vi.useFakeTimers();
    vi.setSystemTime(T0_MS + 2_000);
    const cItem = item("agent_code", {
      payload: "x = 1",
      partial: true,
      started_at: T0,
      ended_at: null,
    });
    const cfg = messageCardConfig(cItem)!;
    const { container } = renderWithQuery(
      <CardHeader item={cItem} config={cfg} expanded={false} onToggle={noop} />,
    );
    expect(container.textContent).toContain("Writing code for 2s");
  });

  it("agent_code with started_at and ended_at → past-tense 'Wrote code for'", () => {
    const cItem = item("agent_code", {
      payload: "x = 1",
      started_at: T0,
      ended_at: at(5_000),
    });
    const cfg = messageCardConfig(cItem)!;
    const { container } = renderWithQuery(
      <CardHeader item={cItem} config={cfg} expanded={false} onToggle={noop} />,
    );
    expect(container.textContent).toContain("Wrote code for 5s");
  });

  it("committed 0ms duration → all three inner blocks show a floored timer", () => {
    const cases: [BackendTimelineItem["kind"], string][] = [
      ["agent_reasoning", "Thought for 0.1s"],
      ["agent_code", "Wrote code for 0.1s"],
      ["code_output", "Ran in 0.1s"],
    ];
    for (const [kind, expected] of cases) {
      const it = item(kind, { payload: "x", started_at: T0, ended_at: T0 });
      const cfg = messageCardConfig(it)!;
      const { container } = renderWithQuery(
        <CardHeader item={it} config={cfg} expanded={false} onToggle={noop} />,
      );
      expect(container.textContent).toContain(expected);
    }
  });

  it("agent_code without SDK calls or timing falls back to 'Code' without a line count", () => {
    const cItem = item("agent_code", {
      payload: "x = 1\ny = 2\nz = 3",
    });
    const cfg = messageCardConfig(cItem)!;
    const { container } = renderWithQuery(
      <CardHeader item={cItem} config={cfg} expanded={false} onToggle={noop} />,
    );
    expect(container.textContent).toContain("Code");
    expect(container.textContent).not.toContain("lines");
  });

  it("agent_code without sdk_calls never scans the payload for call names", () => {
    const cItem = item("agent_code", {
      payload: "meiva.files.read('x')\nstdout, stderr, rc = meiva.shell.run('ls')",
    });
    const cfg = messageCardConfig(cItem)!;
    const { container } = renderWithQuery(
      <CardHeader item={cItem} config={cfg} expanded={false} onToggle={noop} />,
    );
    expect(container.textContent).toContain("Code");
    expect(container.textContent).not.toContain("lines");
    expect(container.textContent).not.toContain("files.read");
    expect(container.textContent).not.toContain("shell.run");
  });

  it("agent_code with external tool source renders tool name without a line count", () => {
    const cItem = item("agent_code", {
      source: "Bash",
      payload: "git status\ngit diff",
      sdk_calls: [{ method: "Bash", count: 1 }],
    });
    const cfg = messageCardConfig(cItem)!;
    expect(cfg.icon?.displayName).toBe("Terminal");
    const { container } = renderWithQuery(
      <CardHeader item={cItem} config={cfg} expanded={false} onToggle={noop} />,
    );
    expect(container.textContent).toContain("Bash");
    expect(container.textContent).not.toContain("lines");
    expect(container.textContent).not.toContain("of code");
    expect(container.textContent).not.toContain("× 1");
  });

  it("code_output with server timestamps shows 'Ran in' duration without a line count", () => {
    const oItem = item("code_output", {
      payload: "line1\nline2",
      started_at: T0,
      ended_at: at(8_000),
    });
    const cfg = messageCardConfig(oItem)!;
    const { container } = renderWithQuery(
      <CardHeader item={oItem} config={cfg} expanded={false} onToggle={noop} />,
    );
    expect(container.textContent).toContain("Ran in 8s");
    expect(container.textContent).not.toContain("lines");
  });

  it("code_output with error text → neutral 'Output' label without error styling or line count", () => {
    const oItem = item("code_output", {
      payload: "ValueError: something went wrong",
    });
    const cfg = messageCardConfig(oItem)!;
    const { container } = renderWithQuery(
      <CardHeader item={oItem} config={cfg} expanded={false} onToggle={noop} />,
    );
    expect(container.textContent).toContain("Output");
    expect(container.textContent).not.toContain("Error");
    expect(container.querySelector(".text-destructive")).toBeNull();
    expect(container.textContent).not.toContain("line");
  });

  it("code_output live execution (partial=true, started_at set) shows 'Running for' and freezes when LiveClockGate closes", () => {
    vi.useFakeTimers();
    vi.setSystemTime(T0_MS + 2_000);
    const oItem = item("code_output", {
      payload: "running...",
      partial: true,
      started_at: T0,
      ended_at: null,
    });
    const cfg = messageCardConfig(oItem)!;
    const { container, rerender } = renderWithQuery(
      <LiveClockGate value>
        <CardHeader item={oItem} config={cfg} expanded={false} onToggle={noop} />
      </LiveClockGate>,
    );
    expect(container.textContent).toContain("Running for 2s");

    rerender(
      <LiveClockGate value={false}>
        <CardHeader item={oItem} config={cfg} expanded={false} onToggle={noop} />
      </LiveClockGate>,
    );
    expect(container.textContent).toBe("Output");
  });
});

describe("CardHeader non-sticky header", () => {
  const chatItem = item("agent_chat", { payload: "hello" });

  it("keeps card headers in normal flow without sticky classes and stays clickable", () => {
    const onToggle = vi.fn();
    const cfg = messageCardConfig(chatItem)!;
    const { container } = renderWithQuery(
      <CardHeader item={chatItem} config={cfg} expanded={true} onToggle={onToggle} />,
    );
    const btn = container.querySelector("button")!;
    expect(btn.className).not.toContain("sticky");
    fireEvent.click(btn);
    expect(onToggle).toHaveBeenCalledTimes(1);
  });
});
