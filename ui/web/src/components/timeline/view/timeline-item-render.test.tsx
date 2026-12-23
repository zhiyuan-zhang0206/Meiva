import { fireEvent, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ChatMarkdownMock, ScrollAreaMock, cleanupTimelineTest, makeItem, render, revealCollapsedCards } from "./timeline-test-mock";
vi.mock("@/components/content/markdown", () => ({ ChatMarkdown: ChatMarkdownMock }));
vi.mock("@/components/ui/scroll-area", () => ({ ScrollArea: ScrollAreaMock }));
import { TimelineView } from "..";
afterEach(cleanupTimelineTest);
describe("ItemView: agent_chat", () => {
  it("partial=false → renders unboxed canvas prose with no streaming marker", () => {
    render(
      <TimelineView items={[makeItem({ kind: "assistant_message", payload: "hello" })]} />,
    );
    expect(screen.getByTestId("agent-message-prose")).toBeTruthy();
    expect(screen.queryByText(/streaming…/)).toBeNull();
    expect(screen.queryByText(/streaming interrupted/i)).toBeNull();
    expect(screen.getByTestId("chat-markdown").textContent).toBe("hello");
  });
  it("partial=true → renders normal prose with no streaming dot and no ellipsis prefix", () => {
    render(
      <TimelineView
        items={[makeItem({ kind: "assistant_message", payload: "in progress", partial: true })]}
      />,
    );
    expect(screen.getByTestId("chat-markdown").textContent).toBe("in progress");
    expect(screen.queryByTestId("streaming-cursor")).toBeNull();
    expect(screen.queryByText(/streaming…/)).toBeNull();
  });
  it("interrupted=true → no InterruptedNotice", () => {
    render(
      <TimelineView
        items={[
          makeItem({
            kind: "assistant_message",
            payload: "broke",
            partial: true,
            interrupted: true,
          }),
        ]}
      />,
    );
    expect(screen.queryByText(/streaming interrupted/i)).toBeNull();
  });
});

describe("ItemView: agent_code + agent_reasoning", () => {
  it("agent_code renders PythonCode below a monochrome 'Tool call' toggle chip without a line count", () => {
    render(
      <TimelineView
        items={[makeItem({ kind: "tool_call", payload: "print(1)" })]}
      />,
    );
    revealCollapsedCards();
    expect(screen.getByTestId("python-code").textContent).toBe("print(1)");
    expect(screen.getByText("Tool call")).toBeTruthy();
    expect(screen.queryByText(/line of code/)).toBeNull();
  });
  it("keeps the highlighter pending, so a code block stays plain source", async () => {
    // meiva:note
    // The shared wrapper injects a chunk whose import never resolves. A macrotask is long enough for the real prism chunk to load and tokenize, so a wrapper that lost its provider would show .token spans here — this is what keeps every timeline test reading plain source.
    // meiva:link ui/web/src/docs/frontend-components/code-blocks.md
    const { container } = render(
      <TimelineView items={[makeItem({ kind: "tool_call", payload: "print(1)\nprint(2)" })]} />,
    );
    revealCollapsedCards();
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(container.querySelector("[data-testid='python-code'] .token")).toBeNull();
    expect(screen.getByTestId("python-code").textContent).toBe("print(1)\nprint(2)");
  });

  it("agent_reasoning renders markdown below a 'Thinking' toggle chip", () => {
    render(
      <TimelineView
        items={[makeItem({ kind: "reasoning", payload: "thinking..." })]}
      />,
    );
    revealCollapsedCards();
    expect(screen.getByTestId("chat-markdown").textContent).toBe("thinking...");
    expect(screen.getByText("Thinking")).toBeTruthy();
  });
});

describe("ItemView: system_prompt", () => {
  const PROMPT = "You are Meiva.\nAct via execute_code.\nThird line.";
  it("collapsed by default: turn wraps the prompt unlabeled, body is hidden", () => {
    render(
      <TimelineView
        items={[makeItem({ kind: "system_note", note_type: "platform_notice", payload: PROMPT, created_at: null })]}
      />,
    );
    expect(screen.queryByText("system prompt")).toBeNull();
    expect(screen.getByTestId("turn-toggle")).toBeTruthy();
    expect(screen.queryByText(/Act via execute_code/)).toBeNull();
    expect(screen.queryByText(/lines/)).toBeNull();
  });
  it("clicking the turn toggle opens the prompt card collapsed without a line count; a second click expands it", () => {
    render(
      <TimelineView
        items={[makeItem({ kind: "system_note", note_type: "platform_notice", payload: PROMPT, created_at: null })]}
      />,
    );
    fireEvent.click(screen.getByTestId("turn-toggle"));
    expect(screen.getByText("Note")).toBeTruthy();
    expect(screen.queryByText(/lines/)).toBeNull();
    expect(screen.queryByText(/Act via execute_code/)).toBeNull();
    fireEvent.click(screen.getByTestId("card-toggle"));
    expect(screen.getByText(/Act via execute_code/)).toBeTruthy();
  });
});

describe("toggle chip: summary on expanded items", () => {
  it("committed thinking chip shows 'Thought for' without a token count", () => {
    render(
      <TimelineView
        items={[
          makeItem({
            kind: "reasoning",
            payload: "ponder",
            started_at: "2026-12-04T05:00:00.000Z",
            ended_at: "2026-12-04T05:00:08.200Z",
            reasoning_tokens: 1234,
          }),
        ]}
      />,
    );
    revealCollapsedCards();
    expect(screen.getAllByText(/Thought for 8s/)).toHaveLength(1);
    expect(screen.queryByText(/tokens/)).toBeNull();
    expect(screen.getByText("ponder")).toBeTruthy();
  });
  it("streaming thinking chip shows live 'Thinking for'", () => {
    render(
      <TimelineView
        turnActive
        items={[
          makeItem({
            kind: "reasoning",
            payload: "ponder",
            partial: true,
            started_at: new Date(Date.now() - 3000).toISOString(),
            ended_at: null,
          }),
        ]}
      />,
    );
    fireEvent.click(screen.getByTestId("turn-toggle"));
    expect(screen.getByText(/Thinking for/)).toBeTruthy();
  });
  it("completed thinking chip shows 'Thought for'", () => {
    render(
      <TimelineView
        items={[
          makeItem({
            kind: "reasoning",
            payload: "ponder",
            started_at: "2026-12-04T05:00:00.000Z",
            ended_at: "2026-12-04T05:00:04.000Z",
          }),
        ]}
      />,
    );
    revealCollapsedCards();
    expect(screen.getAllByText(/Thought for 4s/)).toHaveLength(1);
    expect(screen.queryByText(/Thinking for/)).toBeNull();
  });
  it("interrupted streaming thinking does not tick", () => {
    render(
      <TimelineView
        items={[
          makeItem({
            kind: "reasoning",
            payload: "ponder",
            partial: true,
            interrupted: true,
            started_at: new Date(Date.now() - 3000).toISOString(),
            ended_at: null,
          }),
        ]}
      />,
    );
    revealCollapsedCards();
    expect(screen.queryByText(/Thinking for/)).toBeNull();
  });
  it("thinking with no timing data falls back to a plain 'Thinking' label", () => {
    render(
      <TimelineView items={[makeItem({ kind: "reasoning", payload: "ponder" })]} />,
    );
    revealCollapsedCards();
    expect(screen.queryByText(/Thought for|Thinking for|tokens/)).toBeNull();
    expect(screen.getByText("Thinking")).toBeTruthy();
  });
  it("agent_code chip shows the recorded per-method SDK histogram", () => {
    render(
      <TimelineView
        items={[
          makeItem({
            kind: "tool_call",
            payload: "meiva.files.read('a')\nmeiva.files.read('b')\nstdout, stderr, rc = meiva.shell.run('ls')",
            sdk_calls: [
              { method: "files.read", count: 2 },
              { method: "shell.run", count: 1 },
            ],
          }),
        ]}
      />,
    );
    revealCollapsedCards();
    expect(screen.getAllByText("files.read")).toHaveLength(2);
    expect(screen.getAllByText("shell.run")).toHaveLength(2);
    expect(screen.getAllByText(/× 2/)).toHaveLength(2);
  });
  it("plain-python code chip shows no histogram", () => {
    render(
      <TimelineView items={[makeItem({ kind: "tool_call", payload: "x = 1\nprint(x)" })]} />,
    );
    revealCollapsedCards();
    expect(screen.queryByText(/×/)).toBeNull();
  });
  it("code_output chip shows 'ran in Xs' without a line count when started_at and ended_at are present", () => {
    render(
      <TimelineView
        items={[
          makeItem({
            kind: "tool_call_output",
            payload: "Code execution output [t]:\n\nstdout: hi",
            started_at: "2026-12-04T05:00:00.000Z",
            ended_at: "2026-12-04T05:00:01.300Z",
          }),
        ]}
      />,
    );
    revealCollapsedCards();
    expect(screen.getByText(/Ran in 1s/)).toBeTruthy();
    expect(screen.queryByText(/lines?/)).toBeNull();
  });
  it("code_output without server timestamps shows neutral 'Output' label and no 'ran in' meta", () => {
    render(
      <TimelineView
        items={[makeItem({ kind: "tool_call_output", payload: "stdout: hi" })]}
      />,
    );
    revealCollapsedCards();
    expect(screen.getByText("Output")).toBeTruthy();
    expect(screen.queryByText(/Ran in/)).toBeNull();
  });
  it("streaming code_output chip shows live 'Running for' when started_at is set and ended_at is null", () => {
    render(
      <TimelineView
        turnActive
        items={[
          makeItem({
            kind: "tool_call_output",
            payload: "stdout: hi",
            partial: true,
            started_at: new Date(Date.now() - 3000).toISOString(),
            ended_at: null,
          }),
        ]}
      />,
    );
    fireEvent.click(screen.getByTestId("turn-toggle"));
    expect(screen.getByText(/Running for/)).toBeTruthy();
  });
  it("code_output with started_at but interrupted shows no live clock", () => {
    render(
      <TimelineView
        items={[
          makeItem({
            kind: "tool_call_output",
            payload: "stdout: hi",
            started_at: new Date(Date.now() - 3000).toISOString(),
            ended_at: null,
            interrupted: true,
          }),
        ]}
      />,
    );
    revealCollapsedCards();
    expect(screen.queryByText(/Running for/)).toBeNull();
  });
});

describe("the reason a turn failed", () => {
  it("shows its text outside the folded work before it", () => {
    render(
      <TimelineView
        items={[
          makeItem({ item_id: "1.0", kind: "tool_call", payload: "print(1)" }),
          makeItem({
            item_id: "2.0", kind: "system_note", note_type: "platform_notice",
            source: "status:failed", payload: "The API key is not valid.",
          }),
        ]}
      />,
    );
    expect(screen.getByTestId("turn-toggle")).toBeTruthy();
    expect(screen.getByTestId("marker-error").textContent).toContain("The API key is not valid.");
  });
});

describe("ItemView: inbound_chat source-driven rendering", () => {
  it("source='agent:5' → renders secondary CardHeader 'Message from Agent 5'", () => {
    render(
      <TimelineView
        items={[
          makeItem({
            kind: "system_note",
            note_type: "peer_message",
            source: "agent:5",
            payload: "from agent 5",
          }),
        ]}
      />,
    );
    revealCollapsedCards();
    expect(screen.getByText("Peer message · agent:5")).toBeTruthy();
    expect(screen.getByText("from agent 5")).toBeTruthy();
    expect(screen.queryByTestId("user-message-bubble")).toBeNull();
  });
  it("source='user' → renders right-aligned user-message-bubble with no CardHeader", () => {
    const { container } = render(
      <TimelineView
        items={[
          makeItem({
            kind: "user_message",
            source: "user",
            payload: "from web",
          }),
        ]}
      />,
    );
    expect(screen.getByTestId("user-message-bubble").textContent).toBe("from web");
    expect(container.querySelector('[data-message-role="user"]')).not.toBeNull();
    expect(screen.queryByTestId("card-toggle")).toBeNull();
  });
  it("source='kernel' → renders a Note card", () => {
    render(
      <TimelineView
        items={[
          makeItem({
            kind: "system_note",
            note_type: "platform_notice",
            source: "kernel",
            payload: "from kernel",
          }),
        ]}
      />,
    );
    revealCollapsedCards();
    expect(screen.getByText("Note")).toBeTruthy();
    expect(screen.getByText("from kernel")).toBeTruthy();
  });
  it("source=null → renders a Note card", () => {
    render(
      <TimelineView
        items={[
          makeItem({ kind: "system_note", note_type: "platform_notice", source: null, payload: "no source" }),
        ]}
      />,
    );
    revealCollapsedCards();
    expect(screen.getByText("Note")).toBeTruthy();
    expect(screen.getByText("no source")).toBeTruthy();
  });
});

describe("ItemView: Markdown-authored inbound bodies", () => {
  it("compact summary body goes through ChatMarkdown", () => {
    render(
      <TimelineView
        items={[makeItem({ kind: "system_note", note_type: "compact_summary", note_harness: "meiva", payload: "Compact summary [ts]:\n\n## Goal" })]}
      />,
    );
    revealCollapsedCards();
    expect(screen.getByTestId("chat-markdown").textContent).toBe("Compact summary [ts]:\n\n## Goal");
  });
  it("inter-agent and human inbound_chat bodies go through ChatMarkdown", () => {
    render(
      <TimelineView
        items={[
          makeItem({ item_id: "1.0", kind: "system_note", note_type: "peer_message", source: "agent:7", payload: "see **this**" }),
          makeItem({ item_id: "2.0", kind: "user_message", source: "user", payload: "render **markdown**" }),
        ]}
      />,
    );
    revealCollapsedCards();
    expect(screen.getAllByTestId("chat-markdown").map((n) => n.textContent)).toEqual([
      "see **this**",
      "render **markdown**",
    ]);
  });
  it("system_prompt and system_marker bodies go through ChatMarkdown", () => {
    render(
      <TimelineView
        items={[
          makeItem({ item_id: "0.0", kind: "system_note", note_type: "platform_notice", source: "sdk_hint", payload: "# Role\n\nFollow **rules**" }),
          makeItem({ item_id: "1.0", kind: "system_note", source: "memory", payload: "- [Title](a.md)" }),
          makeItem({ item_id: "2.0", kind: "system_note", source: "sdk_hint", payload: "use **markdown** text" }),
        ]}
      />,
    );
    revealCollapsedCards();
    expect(screen.getAllByTestId("chat-markdown").map((n) => n.textContent)).toEqual([
      "# Role\n\nFollow **rules**",
      "- [Title](a.md)",
      "use **markdown** text",
    ]);
  });
});

describe("ItemView: display-ready inbound_chat", () => {
  it("source='user' renders its display-ready body", () => {
    render(
      <TimelineView
        items={[
          makeItem({
            kind: "user_message",
            source: "user",
            payload: "hello world",
          }),
        ]}
      />,
    );
    expect(screen.getByText("hello world")).toBeTruthy();
  });
  it("non-user inbound_chat renders full payload without splitting a separate header", () => {
    render(
      <TimelineView
        items={[
          makeItem({
            kind: "system_note",
            note_type: "peer_message",
            source: "agent:5",
            payload: "hello world",
          }),
        ]}
      />,
    );
    revealCollapsedCards();
    expect(screen.getByTestId("chat-markdown").textContent).toBe(
      "hello world",
    );
  });
  it("payload without '\\n\\n' → entire payload is body, no header", () => {
    render(
      <TimelineView
        items={[
          makeItem({ kind: "system_note", note_type: "platform_notice", source: "system", payload: "no envelope" }),
        ]}
      />,
    );
    revealCollapsedCards();
    expect(screen.getByText("no envelope")).toBeTruthy();
  });
});

describe("ItemView: code_output", () => {
  it("renders full payload inside a single pre block without splitting the first line or indenting the child body", () => {
    const payload = "Code execution output [2026-05-15]:\n\nstdout: hi";
    const { container } = render(
      <TimelineView
        items={[
          makeItem({
            kind: "tool_call_output",
            payload,
          }),
        ]}
      />,
    );
    revealCollapsedCards();
    const cardToggle = screen.getByTestId("card-toggle");
    expect(cardToggle.className).toContain("px-1");
    expect(cardToggle.className).not.toContain("sm:px-3");
    const pre = container.querySelector("pre");
    expect(pre?.textContent).toBe(payload);
    expect(pre?.parentElement?.className).toContain("px-1");
    expect(pre?.parentElement?.className).not.toContain("pl-5");
  });
});

describe("ItemView: monochrome secondary headers and turn child defaults", () => {
  it("renders Memory and Note marker headers in the shared monochrome style without tinted classes", () => {
    const { container } = render(
      <TimelineView
        items={[
          makeItem({
            item_id: "1.0",
            kind: "system_note",
            source: "memory",
            payload: "[memory] recalled fact",
          }),
          makeItem({
            item_id: "1.1",
            kind: "system_note",
            source: "sdk_hint",
            payload: "[note] monochrome note",
          }),
        ]}
      />,
    );
    fireEvent.click(screen.getByTestId("turn-toggle"));
    const memoryWrapper = screen.getByText("Memory").parentElement;
    const noteWrapper = screen.getByText("Note").parentElement;
    expect(memoryWrapper?.className).not.toContain("violet");
    expect(memoryWrapper?.className).not.toContain("uppercase");
    expect(noteWrapper?.className).not.toContain("fuchsia");
    expect(container.querySelector('[data-testid="card-accent"]')).toBeNull();
  });

  it("renders non-user-facing agent_chat inside a turn expanded by default while keeping other secondary steps collapsed", () => {
    const { container } = render(
      <TimelineView
        items={[
          makeItem({
            item_id: "1.0",
            kind: "reasoning",
            payload: "hidden reasoning",
          }),
          makeItem({
            item_id: "1.1",
            kind: "assistant_message",
            reply_mode: "prefix",
            payload: "internal background note",
          }),
          makeItem({
            item_id: "2.0",
            kind: "assistant_message",
            reply_mode: "naive",
            payload: "final user reply",
          }),
        ]}
      />,
    );
    expect(container.querySelectorAll('[data-testid="agent-message-prose"]')).toHaveLength(1);
    fireEvent.click(screen.getByTestId("turn-toggle"));
    const toggles = screen.getAllByTestId("card-toggle");
    expect(toggles[0].getAttribute("aria-expanded")).toBe("false");
    expect(toggles[1].getAttribute("aria-expanded")).toBe("true");
    expect(screen.queryByText("hidden reasoning")).toBeNull();
    expect(screen.getByText("internal background note")).toBeTruthy();
    fireEvent.click(toggles[1]);
    expect(screen.queryByText("internal background note")).toBeNull();
  });

  it("keeps the latest internal assistant text folded and lets the user expand it", () => {
    render(
      <TimelineView
        items={[
          makeItem({
            item_id: "1.0",
            kind: "assistant_message",
            reply_mode: "prefix",
            payload: "Internal closing text",
          }),
        ]}
      />,
    );
    expect(screen.queryByText("Internal closing text")).toBeNull();
    fireEvent.click(screen.getByTestId("turn-toggle"));
    expect(screen.getByText("Internal closing text")).toBeTruthy();
  });

  it("expands only agent_chat by default inside an opened TurnBlock and collapses notes, attachments, system inbound, and background markers", () => {
    render(
      <TimelineView
        items={[
          makeItem({ item_id: "1.0", kind: "assistant_message", reply_mode: "prefix", payload: "agent internal output" }),
          makeItem({ item_id: "1.1", kind: "system_note", source: "sdk_hint", payload: "hidden sdk note" }),
          makeItem({ item_id: "1.2", kind: "system_note", source: "memory", payload: "hidden memory" }),
          makeItem({ item_id: "1.3", kind: "system_note", source: "lifecycle_restart", payload: "hidden lifecycle" }),
          makeItem({ item_id: "1.4", kind: "system_note", source: "task", payload: "hidden archived note" }),
          makeItem({ item_id: "1.5", kind: "system_note", source: "background_task", payload: "status:hidden bg task" }),
          makeItem({ item_id: "1.6", kind: "system_note", source: "scheduled_wake", payload: "status:hidden wake notice" }),
          makeItem({ item_id: "1.7", kind: "system_note", note_type: "attach", note_harness: "meiva", payload: "hidden attach body" }),
          makeItem({ item_id: "1.8", kind: "system_note", note_type: "platform_notice", source: "shell:1", payload: "hidden shell inbound" }),
          makeItem({ item_id: "1.9", kind: "system_note", note_type: "platform_notice", source: "watcher:2", payload: "hidden watcher inbound" }),
          makeItem({ item_id: "1.10", kind: "system_note", note_type: "platform_notice", source: "schedule:3", payload: "hidden schedule inbound" }),
          makeItem({ item_id: "1.11", kind: "system_note", note_type: "platform_notice", source: "system", payload: "hidden system inbound" }),
        ]}
      />,
    );
    fireEvent.click(screen.getByTestId("turn-toggle"));
    const toggles = screen.getAllByTestId("card-toggle");
    expect(toggles).toHaveLength(12);
    expect(toggles[0].getAttribute("aria-expanded")).toBe("true");
    for (const toggle of toggles.slice(1)) {
      expect(toggle.getAttribute("aria-expanded")).toBe("false");
    }
    expect(screen.getByText("agent internal output")).toBeTruthy();
    expect(screen.queryByText(/hidden /)).toBeNull();
    expect(screen.getAllByText("Note")).toHaveLength(6);
    expect(screen.getByText("Background task")).toBeTruthy();
    expect(screen.getByText("System notice")).toBeTruthy();
    fireEvent.click(toggles[4]);
    expect(screen.getByText("hidden archived note")).toBeTruthy();
  });
});
