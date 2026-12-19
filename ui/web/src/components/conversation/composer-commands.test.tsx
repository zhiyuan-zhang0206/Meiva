import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { renderWithProviders } from "@/test-support/render";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { Composer } from "./composer";

let commandList: { name: string; description: string; instruction_hint: string }[] = [];
const load = vi.fn((_signal?: AbortSignal) => Promise.resolve(commandList));

beforeEach(() => {
  diagnostics.warn.mockClear();
  diagnostics.error.mockClear();
  load.mockImplementation(() => Promise.resolve(commandList));
});

afterEach(() => {
  cleanup();
  commandList = [];
  load.mockReset();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

// meiva:note
// The composer reports a failed command fetch to the sink the shell hands in, so every render in
// this file states one; a test that cares reads what it collected.
const diagnostics = { warn: vi.fn<(message: string) => void>(), error: vi.fn<(message: string, cause: unknown) => void>() };
const baseProps = {
  diagnostics,
  onSend: vi.fn(() => Promise.resolve(true)),
  onStop: vi.fn(),
  hostCommands: { key: "air:agent-7:0:codex", load },
};

function renderComposerTree(ui: React.ReactElement) {
  return renderWithProviders(ui);
}

describe("Composer slash commands", () => {
  const recap = { name: "recap", description: "recap it", instruction_hint: "a focus" };

  const input = () =>
    screen.getByTestId<HTMLTextAreaElement>("composer-input");

  function moveCaret(ta: HTMLTextAreaElement, pos: number) {
    ta.setSelectionRange(pos, pos);
    fireEvent.keyUp(ta, { key: "ArrowLeft" });
  }

  function typeInto(ta: HTMLTextAreaElement, marked: string) {
    const caret = marked.indexOf("|");
    const value = marked.replace("|", "");
    fireEvent.change(ta, { target: { value } });
    if (caret >= 0 && caret !== value.length) moveCaret(ta, caret);
  }

  it("offers no commands without a host command source", async () => {
    commandList = [recap];
    renderComposerTree(<Composer {...baseProps} hostCommands={undefined} mode="idle" />);
    fireEvent.change(input(), { target: { value: "/" } });
    await Promise.resolve();
    expect(screen.queryByTestId("slash-option-recap")).toBeNull();
    expect(load).not.toHaveBeenCalled();
  });

  it("loads each command source once and reuses the cached list when switching back", async () => {
    const compact = {
      name: "compact",
      description: "compact context",
      instruction_hint: "a focus",
    };
    let resolveCompact: (commands: typeof recap[]) => void = () => undefined;
    const loadA = vi.fn(() => Promise.resolve([recap]));
    const loadB = vi.fn(() => new Promise<typeof recap[]>((resolve) => { resolveCompact = resolve; }));
    const a = { key: "air:agent-7:0:codex", load: loadA };
    const b = { key: "air:agent-8:0:codex", load: loadB };
    const { rerender } = renderComposerTree(<Composer {...baseProps} mode="idle" hostCommands={a} />);

    fireEvent.change(input(), { target: { value: "/" } });
    expect(await screen.findByTestId("slash-option-recap")).toBeTruthy();

    rerender(<Composer {...baseProps} mode="idle" hostCommands={b} />);
    fireEvent.change(input(), { target: { value: "/" } });
    expect(screen.queryByTestId("slash-option-recap")).toBeNull();
    resolveCompact([compact]);
    expect(await screen.findByTestId("slash-option-compact")).toBeTruthy();

    rerender(<Composer {...baseProps} mode="idle" hostCommands={a} />);
    fireEvent.change(input(), { target: { value: "/" } });
    expect(await screen.findByTestId("slash-option-recap")).toBeTruthy();
    expect(loadA).toHaveBeenCalledTimes(1);
    expect(loadB).toHaveBeenCalledTimes(1);
  });

  it("logs a command fetch failure and keeps the composer usable", async () => {
    load.mockImplementation(() => Promise.reject(new Error("catalog unavailable")));
    renderComposerTree(<Composer {...baseProps} mode="idle" />);

    await waitFor(() =>
      expect(diagnostics.warn).toHaveBeenCalledWith(
        "[composer] getCommands failed: catalog unavailable",
      ),
    );
    expect(screen.getByTestId("composer-input")).toBeTruthy();
  });

  it("typing '/' opens the dropdown with available commands", async () => {
    commandList = [recap];
    renderComposerTree(<Composer {...baseProps} mode="idle" />);
    const ta = screen.getByTestId("composer-input");
    fireEvent.change(ta, { target: { value: "/" } });
    expect(await screen.findByTestId("slash-option-recap")).toBeTruthy();
  });

  it("cannot apply an open slash option while the send snapshot is locked", async () => {
    commandList = [recap];
    let resolveSend: (value: boolean) => void = () => undefined;
    const onSend = vi.fn(
      () => new Promise<boolean>((resolve) => { resolveSend = resolve; }),
    );
    renderComposerTree(<Composer {...baseProps} mode="idle" onSend={onSend} />);
    const ta = input();
    typeInto(ta, "/rec");
    const option = await screen.findByTestId("slash-option-recap");

    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    await screen.findByRole("button", { name: "Sending" });
    fireEvent.mouseDown(option);
    expect(ta.value).toBe("/rec");

    resolveSend(true);
    await waitFor(() => expect(ta.value).toBe(""));
  });

  const abc = [
    { name: "alpha", description: "", instruction_hint: "" },
    { name: "beta", description: "", instruction_hint: "" },
    { name: "gamma", description: "", instruction_hint: "" },
  ];

  it("ArrowDown / ArrowUp move the active option (and wrap around the ends)", async () => {
    commandList = abc;
    renderComposerTree(<Composer {...baseProps} mode="idle" />);
    const ta = screen.getByTestId("composer-input");
    fireEvent.change(ta, { target: { value: "/" } });
    await screen.findByTestId("slash-option-alpha");
    const sel = () =>
      ["alpha", "beta", "gamma"].find(
        (n) => screen.getByTestId(`slash-option-${n}`).getAttribute("aria-selected") === "true",
      );
    expect(sel()).toBe("alpha");
    fireEvent.keyDown(ta, { key: "ArrowDown" });
    expect(sel()).toBe("beta");
    fireEvent.keyDown(ta, { key: "ArrowUp" });
    expect(sel()).toBe("alpha");
    fireEvent.keyDown(ta, { key: "ArrowUp" });
    expect(sel()).toBe("gamma");
    fireEvent.keyDown(ta, { key: "ArrowDown" });
    expect(sel()).toBe("alpha");
  });

  it("Tab picks the active option — fills `/<name> ` and waits, does not send", async () => {
    commandList = abc;
    const onSend = vi.fn(() => Promise.resolve(true));
    renderComposerTree(<Composer {...baseProps} mode="idle" onSend={onSend} />);
    const ta = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    fireEvent.change(ta, { target: { value: "/" } });
    await screen.findByTestId("slash-option-alpha");
    fireEvent.keyDown(ta, { key: "ArrowDown" });
    fireEvent.keyDown(ta, { key: "Tab" });
    expect(ta.value).toBe("/beta ");
    expect(onSend).not.toHaveBeenCalled();
    expect(ta.selectionStart).toBe(ta.value.length);
    expect(ta.selectionEnd).toBe(ta.value.length);
  });

  it("once the name is committed, the command's instruction_hint shows in the meta row", async () => {
    commandList = [recap];
    renderComposerTree(<Composer {...baseProps} mode="idle" />);
    const ta = screen.getByTestId("composer-input");
    const meta = () => screen.getByTestId("composer-meta").textContent;
    fireEvent.change(ta, { target: { value: "/recap" } });
    await screen.findByTestId("slash-option-recap");
    expect(screen.queryByTestId("composer-meta")).toBeNull();
    fireEvent.change(ta, { target: { value: "/recap " } });
    await waitFor(() => expect(meta()).toBe("a focus"));
  });

  it("renders no hint row for an unknown command or a command with an empty hint", async () => {
    commandList = abc;
    renderComposerTree(<Composer {...baseProps} mode="idle" />);
    const ta = screen.getByTestId("composer-input");
    fireEvent.change(ta, { target: { value: "/alpha " } });
    await waitFor(() => expect(screen.queryByTestId("composer-meta")).toBeNull());
    fireEvent.change(ta, { target: { value: "/zzz " } });
    expect(screen.queryByTestId("composer-meta")).toBeNull();
  });

  it("Enter on a partial name fills `/<name> ` and waits — does not send", async () => {
    commandList = [recap];
    const onSend = vi.fn(() => Promise.resolve(true));
    renderComposerTree(<Composer {...baseProps} mode="idle" onSend={onSend} />);
    const ta = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    fireEvent.change(ta, { target: { value: "/rec" } });
    await screen.findByTestId("slash-option-recap");
    fireEvent.keyDown(ta, { key: "Enter" });
    expect(ta.value).toBe("/recap ");
    expect(onSend).not.toHaveBeenCalled();
    expect(screen.queryByTestId("slash-option-recap")).toBeNull();
  });

  it("after filling, typing the instruction + Enter sends the raw `/<name> <instruction>`", async () => {
    commandList = [recap];
    const onSend = vi.fn(() => Promise.resolve(true));
    renderComposerTree(<Composer {...baseProps} mode="idle" onSend={onSend} />);
    const ta = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    fireEvent.change(ta, { target: { value: "/rec" } });
    await screen.findByTestId("slash-option-recap");
    fireEvent.keyDown(ta, { key: "Enter" });
    expect(ta.value).toBe("/recap ");
    fireEvent.change(ta, { target: { value: "/recap just the PRs" } });
    fireEvent.keyDown(ta, { key: "Enter" });
    await waitFor(() =>
      expect(onSend).toHaveBeenCalledWith("/recap just the PRs", [], expect.any(String), undefined, "steer"),
    );
  });

  it("a fully-typed slash message (whitespace present) sends raw — dropdown is open but Enter sends", async () => {
    commandList = [recap];
    const onSend = vi.fn(() => Promise.resolve(true));
    renderComposerTree(<Composer {...baseProps} mode="idle" onSend={onSend} />);
    const ta = screen.getByTestId("composer-input");
    fireEvent.change(ta, { target: { value: "/recap just the PRs" } });
    expect(screen.queryByTestId("slash-option-recap")).toBeNull();
    fireEvent.keyDown(ta, { key: "Enter" });
    await waitFor(() =>
      expect(onSend).toHaveBeenCalledWith("/recap just the PRs", [], expect.any(String), undefined, "steer"),
    );
  });

  it("clicking a command option fills `/<name> ` and waits — does not send", async () => {
    commandList = [recap];
    const onSend = vi.fn(() => Promise.resolve(true));
    renderComposerTree(<Composer {...baseProps} mode="idle" onSend={onSend} />);
    const ta = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    fireEvent.change(ta, { target: { value: "/" } });
    const option = await screen.findByTestId("slash-option-recap");
    fireEvent.mouseDown(option);
    await waitFor(() => expect(ta.value).toBe("/recap "));
    expect(onSend).not.toHaveBeenCalled();
  });

  it("Escape dismisses the dropdown, then Enter sends the raw text", async () => {
    commandList = [recap];
    const onSend = vi.fn(() => Promise.resolve(true));
    renderComposerTree(<Composer {...baseProps} mode="idle" onSend={onSend} />);
    const ta = screen.getByTestId("composer-input");
    fireEvent.change(ta, { target: { value: "/recap" } });
    await screen.findByTestId("slash-option-recap");
    fireEvent.keyDown(ta, { key: "Escape" });
    await waitFor(() => expect(screen.queryByTestId("slash-option-recap")).toBeNull());
    fireEvent.keyDown(ta, { key: "Enter" });
    await waitFor(() =>
      expect(onSend).toHaveBeenCalledWith("/recap", [], expect.any(String), undefined, "steer"),
    );
  });

  it("a non-matching /token sends as plain text (no dropdown)", async () => {
    commandList = [recap];
    const onSend = vi.fn(() => Promise.resolve(true));
    renderComposerTree(<Composer {...baseProps} mode="idle" onSend={onSend} />);
    const ta = screen.getByTestId("composer-input");
    fireEvent.change(ta, { target: { value: "/nope" } });
    await Promise.resolve();
    expect(screen.queryByTestId("slash-option-recap")).toBeNull();
    fireEvent.keyDown(ta, { key: "Enter" });
    await waitFor(() =>
      expect(onSend).toHaveBeenCalledWith("/nope", [], expect.any(String), undefined, "steer"),
    );
  });

  const compact = { name: "compact", description: "compact context", instruction_hint: "an instruction hint" };

  it("sends raw multi-command text through to onSend", async () => {
    commandList = [recap, compact];
    const onSend = vi.fn(() => Promise.resolve(true));
    renderComposerTree(<Composer {...baseProps} mode="idle" onSend={onSend} />);
    const ta = input();
    typeInto(ta, "/compact /update");
    await Promise.resolve();
    expect(screen.queryByTestId("slash-option-compact")).toBeNull();
    fireEvent.keyDown(ta, { key: "Enter" });
    await waitFor(() =>
      expect(onSend).toHaveBeenCalledWith("/compact /update", [], expect.any(String), undefined, "steer"),
    );
  });

  it("a slash mid-message never opens the dropdown — Enter sends the raw text (user ruling #836)", async () => {
    commandList = [recap, compact];
    const onSend = vi.fn(() => Promise.resolve(true));
    renderComposerTree(<Composer {...baseProps} mode="idle" onSend={onSend} />);
    const ta = input();
    typeInto(ta, "hello /compact");
    await Promise.resolve();
    expect(screen.queryByTestId("slash-option-compact")).toBeNull();
    fireEvent.keyDown(ta, { key: "Enter" });
    await waitFor(() =>
      expect(onSend).toHaveBeenCalledWith("hello /compact", [], expect.any(String), undefined, "steer"),
    );
  });

  it("the instruction hint follows the FIRST command only (#836)", async () => {
    commandList = [recap, compact];
    renderComposerTree(<Composer {...baseProps} mode="idle" />);
    const ta = input();
    const meta = () => screen.getByTestId("composer-meta").textContent;
    typeInto(ta, "/compact ping /recap the PRs");
    await waitFor(() => expect(meta()).toBe("an instruction hint"));
    moveCaret(ta, "/compact ping /recap the".length);
    await waitFor(() => expect(meta()).toBe("an instruction hint"));
    moveCaret(ta, "/compact".length);
    await waitFor(() => expect(screen.queryByTestId("composer-meta")).toBeNull());
  });

  it("mid-message slash does not surface a hint (#836)", async () => {
    commandList = [recap, compact];
    renderComposerTree(<Composer {...baseProps} mode="idle" />);
    typeInto(input(), "heads up /compact ping");
    await waitFor(() => expect(screen.queryByTestId("composer-meta")).toBeNull());
  });

  it("a later command in the message gets no dropdown (#836)", async () => {
    commandList = [recap, compact];
    renderComposerTree(<Composer {...baseProps} mode="idle" />);
    typeInto(input(), "/compact ping /rec");
    await Promise.resolve();
    expect(screen.queryByTestId("slash-option-recap")).toBeNull();
  });

  it("a command started mid-message gets no dropdown (#836)", async () => {
    commandList = [recap];
    renderComposerTree(<Composer {...baseProps} mode="idle" />);
    typeInto(input(), "look at this /rec");
    await Promise.resolve();
    expect(screen.queryByTestId("slash-option-recap")).toBeNull();
  });

  it("a command typed in front of existing text gets a dropdown", async () => {
    commandList = [recap];
    renderComposerTree(<Composer {...baseProps} mode="idle" />);
    typeInto(input(), " /rec| the PRs are piling up");
    expect(await screen.findByTestId("slash-option-recap")).toBeTruthy();
  });

  it("a mid-message slash cannot be selected — Enter sends the raw text (#836)", async () => {
    commandList = [recap, compact];
    const onSend = vi.fn(() => Promise.resolve(true));
    renderComposerTree(<Composer {...baseProps} mode="idle" onSend={onSend} />);
    const ta = input();
    typeInto(ta, "/compact ping /rec");
    await Promise.resolve();
    expect(screen.queryByTestId("slash-option-recap")).toBeNull();
    fireEvent.keyDown(ta, { key: "Enter" });
    await waitFor(() =>
      expect(onSend).toHaveBeenCalledWith("/compact ping /rec", [], expect.any(String), undefined, "steer"),
    );
  });

  it("selecting mid-message keeps both sides and reuses the existing space", async () => {
    commandList = [recap];
    renderComposerTree(<Composer {...baseProps} mode="idle" />);
    const ta = input();
    typeInto(ta, " /rec| the PRs");
    await screen.findByTestId("slash-option-recap");
    fireEvent.keyDown(ta, { key: "Enter" });
    expect(ta.value).toBe(" /recap the PRs");
    expect(ta.selectionStart).toBe(" /recap ".length);
  });

  it("selecting a name that is already spelled out just moves the caret past it", async () => {
    commandList = [recap];
    renderComposerTree(<Composer {...baseProps} mode="idle" />);
    const ta = input();
    typeInto(ta, "/recap| ");
    await screen.findByTestId("slash-option-recap");
    fireEvent.keyDown(ta, { key: "Enter" });
    expect(ta.value).toBe("/recap ");
    expect(ta.selectionStart).toBe("/recap ".length);
    await waitFor(() => expect(screen.queryByTestId("slash-option-recap")).toBeNull());
  });

  it("a path-shaped token doesn't open the dropdown", async () => {
    commandList = [recap];
    const onSend = vi.fn(() => Promise.resolve(true));
    renderComposerTree(<Composer {...baseProps} mode="idle" onSend={onSend} />);
    const ta = input();
    typeInto(ta, "read /etc/hosts");
    await Promise.resolve();
    expect(screen.queryByTestId("slash-option-recap")).toBeNull();
    fireEvent.keyDown(ta, { key: "Enter" });
    await waitFor(() =>
      expect(onSend).toHaveBeenCalledWith("read /etc/hosts", [], expect.any(String), undefined, "steer"),
    );
  });

  it("loads namespaced slash commands via hostCommands", async () => {
    const hostLoad = vi.fn(() => Promise.resolve([
      { name: "meiva-workflow:plan", description: "Plan work", instruction_hint: "goal" },
      recap,
    ]));
    const onSend = vi.fn(() => Promise.resolve(true));
    renderComposerTree(
      <Composer
        {...baseProps}
        mode="idle"
        hostCommands={{ key: "air:agent-1:0:codex", load: hostLoad }}
        onSend={onSend}
      />,
    );
    const ta = input();
    typeInto(ta, "/plan");
    await screen.findByTestId("slash-option-meiva-workflow:plan");
    expect(hostLoad).toHaveBeenCalledTimes(1);

    fireEvent.keyDown(ta, { key: "Enter" });
    expect(ta.value).toBe("/meiva-workflow:plan ");
    expect(screen.getByText("goal")).toBeTruthy();

    typeInto(ta, "/meiva-workflow:plan ship slash skills");
    fireEvent.keyDown(ta, { key: "Enter" });
    await waitFor(() =>
      expect(onSend).toHaveBeenCalledWith(
        "/meiva-workflow:plan ship slash skills",
        [],
        expect.any(String),
        undefined,
        "steer",
      ),
    );
  });
});
