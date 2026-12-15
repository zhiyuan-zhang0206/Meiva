import { fireEvent, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ChatMarkdownMock, ScrollAreaMock, cleanupTimelineTest, makeItem, render, revealCollapsedCards, setUserSettings } from "./timeline-test-mock";

vi.mock("@/components/content/markdown", () => ({ ChatMarkdown: ChatMarkdownMock }));
vi.mock("@/components/ui/scroll-area", () => ({ ScrollArea: ScrollAreaMock }));
import { TimelineView } from "..";
import type { BackendTimelineItem } from "@/lib/contracts/types";

afterEach(() => {
  cleanupTimelineTest();
});
describe("work block expansion", () => {
  const runToggle = () => screen.getByTestId("turn-toggle");

  it("keeps the Owner block and its manually opened tool card across settlement", () => {
    setUserSettings({ "display.expand_working_block": true });
    const ownerWorkTurn = { id: "owner-live:test:1:1", active: true, startedAt: null, endedAt: null };
    const prompt = makeItem({ item_id: "owner-live:test:1:1:0", kind: "inbound_chat", source: "user", payload: "Open the folder" });
    const call = {
      ...makeItem({ item_id: "owner-live:test:1:1:call", kind: "agent_code", source: "run_command", payload: "ls -la /fixture", created_at: null }),
      ownerWorkTurn,
    } satisfies BackendTimelineItem;
    const note = {
      ...makeItem({ item_id: "owner-live:test:1:1:note", kind: "agent_chat", payload: "An internal note", user_facing: false, created_at: null }),
      ownerWorkTurn,
    } satisfies BackendTimelineItem;
    const draft = makeItem({
      item_id: "owner-live-draft:1:0", kind: "agent_chat", payload: "I found it.", partial: true,
    });
    const { rerender } = render(
      <TimelineView items={[prompt, call, note, draft]} threadKey="first" turnActive />,
    );
    const block = runToggle().closest("[data-turn-id]");
    expect(runToggle().getAttribute("aria-expanded")).toBe("true");
    expect(runToggle().textContent).toBe("Working");
    expect(screen.getByText(note.payload)).toBeTruthy();
    expect(screen.queryByText(call.payload)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /run_command/ }));
    expect(screen.getByText(call.payload)).toBeTruthy();
    fireEvent.click(runToggle());
    fireEvent.click(runToggle());

    const reply = makeItem({ item_id: "owner-live:test:1:1:1", kind: "agent_chat", payload: "Here is the report." });
    const settled = [call, note].map((item) => ({ ...item, ownerWorkTurn: { ...ownerWorkTurn, active: false } }));
    rerender(<TimelineView items={[prompt, ...settled, reply]} threadKey="first" />);
    expect(runToggle().closest("[data-turn-id]")).toBe(block);
    expect(runToggle().getAttribute("aria-expanded")).toBe("true");
    expect(runToggle().textContent).toBe("Worked");
    expect(screen.getByText(call.payload)).toBeTruthy();
    expect(screen.getByText(note.payload)).toBeTruthy();
    expect(screen.getByText(reply.payload)).toBeTruthy();
  });

  it("renders a settled scheduled turn with just a hidden note and proven timing", () => {
    const ownerWorkTurn = {
      id: "owner-live:test:1:2", active: false,
      startedAt: "2026-12-14T12:00:00Z", endedAt: "2026-12-14T12:00:04Z",
    };
    const items = [
      { ...makeItem({ item_id: "schedule", kind: "inbound_chat", source: "schedule", payload: "Check the status" }), ownerWorkTurn },
      { ...makeItem({ item_id: "note", kind: "agent_chat", user_facing: false, payload: "Nothing to report" }), ownerWorkTurn },
    ];
    render(<TimelineView items={items} />);
    expect(runToggle().textContent).toBe("Worked for 4s");
    expect(screen.queryByText("Nothing to report")).toBeNull();
    fireEvent.click(runToggle());
    expect(screen.getByText("Schedule")).toBeTruthy();
    expect(screen.getByText("Nothing to report")).toBeTruthy();
  });

  it("starts a scheduled Owner block before work arrives and keeps its identity", () => {
    vi.useFakeTimers();
    try {
      const now = Date.now();
      const ownerWorkTurn = {
        id: "owner-live:test:1:3", active: true, startedAt: new Date(now).toISOString(), endedAt: null,
      };
      const input = { ...makeItem({ item_id: "schedule", kind: "inbound_chat", source: "schedule", payload: "Check status" }), ownerWorkTurn };
      const step = { ...makeItem({ item_id: "step", kind: "agent_reasoning", payload: "Check status" }), ownerWorkTurn };
      const { rerender } = render(<TimelineView items={[input]} turnActive />);
      const block = runToggle().closest("[data-turn-id]");
      expect(block?.getAttribute("data-turn-member-ids")).toBe("schedule");
      expect(runToggle().textContent).toBe("Working for 1s");
      fireEvent.click(runToggle());
      expect(screen.getByText("Schedule").closest("[data-turn-id]")).toBe(block);
      rerender(<TimelineView items={[input, step]} turnActive />);
      expect(runToggle().closest("[data-turn-id]")).toBe(block);
    } finally {
      vi.useRealTimers();
    }
  });

  it.each([
    [false, null, null, "Worked for 3s"],
    [false, "2026-12-14T12:00:00Z", null, "Worked for 4s"],
    [false, "2026-12-14T12:00:01.800Z", "2026-12-14T12:00:02Z", "Worked for 1s"],
    [false, "2026-12-14T12:00:05Z", null, "Worked"],
  ] as const)("uses step timing when Owner turn timing predates the timing table (%s, %s, %s)", (active, startedAt, endedAt, label) => {
    const ownerWorkTurn = { id: "owner-live:test:1:2", active, startedAt, endedAt };
    const input = { ...makeItem({ item_id: "input", kind: "inbound_chat", source: "user", payload: "Inspect the fixture" }), ownerWorkTurn };
    const step = {
      ...makeItem({
        item_id: "step", kind: "agent_code", payload: "Inspect fixture",
        created_at: "2026-12-14T12:00:01Z",
      }),
      ownerWorkTurn,
    };
    const { rerender } = render(<TimelineView items={[input]} turnActive={active} />);
    rerender(<TimelineView items={[input, step]} turnActive={active} />);
    const result = {
      ...makeItem({
        item_id: "result", kind: "code_output", payload: "Done",
        created_at: "2026-12-14T12:00:04Z",
      }),
      ownerWorkTurn,
    };
    rerender(<TimelineView items={[input, step, result]} turnActive={active} />);
    expect(runToggle().textContent).toBe(label);
  });

  it("keeps parent work and reply visible through a background wait and opens a new live block after the return", () => {
    const now = Date.now();
    const startIso = new Date(now - 2_000).toISOString();
    const prompt = makeItem({ item_id: "h1.0", kind: "inbound_chat", source: "user", payload: "Check the build" });
    const tools = [
      makeItem({ item_id: "h2.0", kind: "agent_code", source: "invoke_subagent", payload: '{"task":"Verify build"}', started_at: startIso, ended_at: startIso }),
      makeItem({ item_id: "h2.1", kind: "agent_code", source: "run_command", payload: '{"command":"pnpm build"}', started_at: startIso, ended_at: null }),
    ];
    const answer = makeItem({ item_id: "h3.0", kind: "agent_chat", payload: "I'll report when the build finishes." });
    const receipt = makeItem({ item_id: "h5.0", kind: "system_marker", source: "background_task", payload: "The build passed.", started_at: startIso, ended_at: startIso });
    const reasoning = makeItem({ item_id: "h6.0", kind: "agent_reasoning", payload: "Check the returned build summary", started_at: startIso, ended_at: null });
    const { rerender, unmount } = render(<TimelineView turnActive items={[prompt, ...tools]} threadKey="parent" />);
    expect(runToggle().textContent).toContain("Working for");
    fireEvent.click(runToggle());
    revealCollapsedCards();
    expect(screen.getByText(/Verify build/)).toBeTruthy();
    expect(screen.getByText(/pnpm build/)).toBeTruthy();

    const answered = [prompt, ...tools, answer];
    const thinking = [...answered, makeItem({ item_id: "4.0", kind: "agent_reasoning", payload: "", partial: true })];
    const executing = [...thinking, makeItem({ item_id: "4.1", kind: "code_output", payload: "", execPending: true })];
    for (const items of [answered, thinking, executing]) {
      rerender(<TimelineView turnActive items={items} threadKey="parent" />);
      expect(screen.getByText(answer.payload)).toBeTruthy();
      expect(screen.getByText(/Verify build/)).toBeTruthy();
      expect(screen.queryByText(/Working for/)).toBeNull();
      expect(runToggle().getAttribute("aria-expanded")).toBe("true");
    }

    const resumed = [...answered, receipt, reasoning];
    rerender(<TimelineView turnActive items={resumed} threadKey="parent" />);
    const active = screen.getByRole("button", { name: /Working for/ });
    expect(active.getAttribute("aria-expanded")).toBe("false");
    fireEvent.click(active);
    revealCollapsedCards();
    expect(screen.getByText(receipt.payload)).toBeTruthy();
    expect(screen.getByText(reasoning.payload)).toBeTruthy();

    rerender(<TimelineView items={[]} threadKey="another-agent" />);
    expect(screen.queryByText(/Working for/)).toBeNull();
    rerender(<TimelineView items={resumed} threadKey="parent" />);
    expect(screen.queryByText(/Working for/)).toBeNull();
    unmount();
    render(<TimelineView items={resumed} threadKey="parent" />);
    expect(screen.queryByText(/Working for/)).toBeNull();
    expect(screen.getAllByTestId("turn-toggle").map((toggle) => toggle.getAttribute("aria-expanded"))).toEqual(["false", "false"]);
  });

  it("keeps an empty pending code_output inline until its completed server-stamped result arrives", () => {
    const startedAt = Date.now() - 3_000;
    const startedIso = new Date(startedAt).toISOString();
    const prompt = makeItem({ item_id: "1.0", kind: "inbound_chat", source: "user", payload: "Run a command" });
    const pendingOut = makeItem({
      item_id: "2.0",
      kind: "code_output",
      payload: "",
      started_at: startedIso,
      ended_at: null,
      execPending: true,
      partial: true,
    });
    const { container, rerender } = render(
      <TimelineView turnActive activeTurnStartedAt={startedIso} items={[prompt, pendingOut]} />,
    );

    expect(screen.getByTestId("pending-live-activity-window").textContent).toMatch(/Working for [34]s/);
    expect(screen.queryByTestId("turn-toggle")).toBeNull();

    const command = makeItem({
      item_id: "1.1",
      kind: "agent_code",
      source: "run_command",
      payload: '{"command":"true"}',
      started_at: startedIso,
      ended_at: startedIso,
    });
    rerender(<TimelineView turnActive activeTurnStartedAt={startedIso} items={[prompt, command, pendingOut]} />);
    fireEvent.click(runToggle());
    expect(screen.getByText(/Running for/)).toBeTruthy();

    const completedOut = makeItem({
      item_id: "2.0",
      kind: "code_output",
      payload: "",
      started_at: startedIso,
      ended_at: startedIso,
    });
    rerender(<TimelineView items={[prompt, completedOut]} />);
    revealCollapsedCards();
    expect(container.querySelector('.timeline-item[data-item-id="2.0"]')).toBeTruthy();
  });

  it("retains a committed empty output with no duration after loading history", () => {
    const command = makeItem({ item_id: "s1.9.1.0", kind: "agent_code", source: "run_command", payload: '{"command":"true"}' });
    const output = makeItem({ item_id: "s1.9.2.0", kind: "code_output", payload: "" });
    const history = [command, output];

    const { container } = render(<TimelineView items={history} />);
    fireEvent.click(runToggle());
    expect(container.querySelector('.timeline-item[data-item-id="s1.9.2.0"]')).toBeTruthy();
    expect(screen.getByText("Output")).toBeTruthy();
  });

  it("contains a streamed SSE error as a collapsed card before and after committing the timeline", () => {
    const items = [makeItem({
      item_id: "_marker.1970-01-01T00:00:01.000Z", kind: "system_marker", payload: "error:SSE failure retained",
    })];
    const { rerender } = render(<TimelineView turnActive items={items} />);
    expect(runToggle().getAttribute("aria-expanded")).toBe("false");
    expect(screen.queryByText(/SSE failure retained/)).toBeNull();
    rerender(<TimelineView items={JSON.parse(JSON.stringify(items)) as BackendTimelineItem[]} />);
    expect(runToggle().getAttribute("aria-expanded")).toBe("false");
    fireEvent.click(runToggle());
    const cardToggle = screen.getByTestId("card-toggle");
    expect(cardToggle.getAttribute("aria-expanded")).toBe("false");
    expect(cardToggle.textContent).toBe("Error");
    expect(screen.queryByTestId("marker-error")).toBeNull();
    fireEvent.click(cardToggle);
    expect(screen.getByTestId("marker-error").textContent).toContain("SSE failure retained");
  });

  it.each([
    {
      source: "background_task",
      payload: 'status:Task id "conversation/task-6775" finished with result:\nCommand exited with code 0.\nLog: file:///tmp/task-6775.log',
      title: "Background task",
    },
    { source: null, payload: "error:isolated failure", title: "Error" },
    { source: null, payload: "status:Retrying attempt 2", title: "System notice" },
    { source: "future_source", payload: "unexpected marker body", title: "Unrecognized system_marker" },
  ])("keeps $source $payload collapsed in a categorized card through live updates, settling and reload", ({ source, payload, title }) => {
    const marker = makeItem({ item_id: "h18417887.0", kind: "system_marker", source, payload, user_facing: true });
    const { rerender, unmount } = render(<TimelineView turnActive items={[marker]} />);
    expect(screen.getAllByTestId("turn-toggle")).toHaveLength(1);
    expect(screen.queryByText(/isolated failure|Retrying attempt|finished with result|unexpected marker body/)).toBeNull();
    const reply = makeItem({ item_id: "h18417888.0", kind: "agent_chat", payload: "Visible human reply", user_facing: true });
    const updated = [marker, makeItem({ item_id: "h18417887.1", kind: "agent_reasoning", payload: "internal thought" }), reply];
    rerender(<TimelineView turnActive items={updated} />);
    rerender(<TimelineView items={updated} />);
    expect(screen.getAllByTestId("turn-toggle")).toHaveLength(1);
    expect(screen.getByText("Visible human reply")).toBeTruthy();
    expect(screen.queryByText(/isolated failure|Retrying attempt|finished with result|unexpected marker body/)).toBeNull();
    fireEvent.click(runToggle());
    const cardToggle = screen.getByRole("button", { name: title });
    expect(cardToggle.getAttribute("aria-expanded")).toBe("false");
    expect(screen.queryByText(/isolated failure|Retrying attempt|finished with result|unexpected marker body/)).toBeNull();
    fireEvent.click(cardToggle);
    expect(screen.getByText(/isolated failure|Retrying attempt|finished with result|unexpected marker body/)).toBeTruthy();
    if (payload.startsWith("status:")) {
      expect(screen.queryByText(/^status:/)).toBeNull();
    }
    unmount();
    render(<TimelineView items={JSON.parse(JSON.stringify(updated)) as BackendTimelineItem[]} />);
    expect(runToggle().getAttribute("aria-expanded")).toBe("false");
    expect(screen.getByText("Visible human reply")).toBeTruthy();
    expect(screen.queryByText(/isolated failure|Retrying attempt|finished with result|unexpected marker body/)).toBeNull();
  });

  it("starts live work collapsed and reveals its summary and details on click", () => {
    const now = Date.now();
    render(
      <TimelineView
        turnActive
        items={[
          makeItem({ item_id: "1.0", kind: "inbound_chat", source: "agent:7", payload: "incoming update", started_at: new Date(now - 5_000).toISOString(), ended_at: new Date(now - 5_000).toISOString() }),
          makeItem({ item_id: "1.1", kind: "agent_reasoning", payload: "live thought", started_at: new Date(now - 5_000).toISOString(), ended_at: null }),
        ]}
      />,
    );

    const toggle = runToggle();
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(toggle.textContent).toBe("Working for 5s");
    expect(screen.queryByText("incoming update")).toBeNull();

    fireEvent.click(toggle);
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    expect(screen.getByText("Working for 5s")).toBeTruthy();
    expect(screen.getByText("1 turn · 1 agent message")).toBeTruthy();
    const message = screen.getByRole("button", { name: "Agent 7" });
    expect(message.getAttribute("aria-expanded")).toBe("false");
    expect(screen.queryByText("incoming update")).toBeNull();
    expect(screen.queryByText("live thought")).toBeNull();
    fireEvent.click(message);
    expect(screen.getByText("incoming update")).toBeTruthy();

    fireEvent.click(toggle);
    setUserSettings({ "display.expand_working_block": true });
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(toggle.textContent).toBe("Working for 5s");
  });

  it("drops a pinned turn expansion when the timeline thread changes", () => {
    const threadAItems = [
      makeItem({ item_id: "1.0", kind: "agent_reasoning", payload: "thread A thinking" }),
      makeItem({ item_id: "1.1", kind: "agent_code", payload: "thread A code" }),
    ];
    const { rerender } = render(
      <TimelineView threadKey="1" items={threadAItems} />,
    );

    expect(runToggle().getAttribute("aria-expanded")).toBe("false");
    fireEvent.click(runToggle());
    expect(runToggle().getAttribute("aria-expanded")).toBe("true");
    expect(screen.getAllByTestId("card-toggle")).toHaveLength(2);
    fireEvent.click(screen.getAllByTestId("card-toggle")[1]);
    expect(screen.getByTestId("python-code").textContent).toBe("thread A code");

    rerender(
      <TimelineView
        threadKey="1"
        items={[
          makeItem({ item_id: "1.0", kind: "agent_reasoning", payload: "thread A update" }),
          makeItem({ item_id: "1.1", kind: "agent_code", payload: "thread A updated code" }),
        ]}
      />,
    );
    expect(runToggle().getAttribute("aria-expanded")).toBe("true");
    expect(screen.getByTestId("python-code").textContent).toBe("thread A updated code");

    rerender(
      <TimelineView
        threadKey="2"
        items={[
          makeItem({ item_id: "1.0", kind: "agent_reasoning", payload: "thread B thinking" }),
          makeItem({ item_id: "1.1", kind: "agent_code", payload: "thread B code" }),
        ]}
      />,
    );
    expect(runToggle().getAttribute("aria-expanded")).toBe("false");
    expect(screen.queryByTestId("python-code")).toBeNull();
  });

  it("drops a pinned inner-card expansion on a live turn when the timeline thread changes", () => {
    setUserSettings({ "display.expand_working_block": true });
    const { rerender } = render(
      <TimelineView
        turnActive
        threadKey="1"
        items={[
          makeItem({ item_id: "1.0", kind: "agent_reasoning", payload: "thread A thinking" }),
          makeItem({ item_id: "1.1", kind: "agent_code", payload: "thread A code" }),
        ]}
      />,
    );

    expect(runToggle().getAttribute("aria-expanded")).toBe("true");
    expect(screen.queryByTestId("python-code")).toBeNull();
    fireEvent.click(screen.getAllByTestId("card-toggle")[1]);
    expect(screen.getByTestId("python-code").textContent).toBe("thread A code");

    rerender(
      <TimelineView
        turnActive
        threadKey="2"
        items={[
          makeItem({ item_id: "1.0", kind: "agent_reasoning", payload: "thread B thinking" }),
          makeItem({ item_id: "1.1", kind: "agent_code", payload: "thread B code" }),
        ]}
      />,
    );
    expect(runToggle().getAttribute("aria-expanded")).toBe("true");
    expect(screen.queryByTestId("python-code")).toBeNull();
  });

  it("folds a run of ≥2 secondary items into one turn block between primary messages", () => {
    render(
      <TimelineView
        items={[
          makeItem({ item_id: "0.0", kind: "agent_chat", payload: "hi" }),
          makeItem({ item_id: "1.0", kind: "agent_reasoning", payload: "thinking" }),
          makeItem({ item_id: "1.1", kind: "agent_code", payload: "x=1" }),
          makeItem({ item_id: "1.2", kind: "code_output", payload: "out" }),
          makeItem({ item_id: "2.0", kind: "agent_chat", payload: "done" }),
        ]}
      />,
    );
    const runHeader = runToggle();
    expect(runHeader.textContent).not.toContain("1 turn");
    expect(runHeader.getAttribute("aria-expanded")).toBe("false");
    expect(runHeader.getAttribute("title")).toBeNull();
    revealCollapsedCards();
    expect(runHeader.getAttribute("aria-expanded")).toBe("true");
    expect(screen.getAllByTestId("chat-markdown").map((m) => m.textContent)).toEqual([
      "hi",
      "thinking",
      "done",
    ]);
    expect(screen.getByTestId("python-code").textContent).toBe("x=1");
  });

  it("a lone secondary item is wrapped in a work block (always collapsible)", () => {
    render(
      <TimelineView
        items={[
          makeItem({ item_id: "0.0", kind: "agent_chat", payload: "a" }),
          makeItem({ item_id: "1.0", kind: "inbound_chat", source: "agent:7", payload: "ping" }),
          makeItem({ item_id: "2.0", kind: "agent_chat", payload: "b" }),
        ]}
      />,
    );
    const runButton = runToggle();
    const runHeader = runButton.closest("[data-turn-header]")!;
    expect(runHeader.textContent).not.toContain("1 agent message");
    fireEvent.click(runButton);
    expect(runHeader.textContent).toContain("1 agent message");
    expect(runButton.textContent).not.toContain("1 agent message");
    const message = screen.getByRole("button", { name: "Agent 7" });
    expect(message.getAttribute("aria-expanded")).toBe("false");
    expect(screen.queryByText("ping")).toBeNull();
    fireEvent.click(message);
    expect(screen.getByText("ping")).toBeTruthy();
  });

  it("keeps a manually opened child open when its live turn settles", () => {
    setUserSettings({ "display.expand_working_block": true });
    const items = [makeItem({ item_id: "1.0", kind: "agent_reasoning", payload: "live thought" })];
    const { rerender } = render(<TimelineView turnActive items={items} />);
    const card = () => screen.getByTestId("card-toggle");
    expect(card().getAttribute("aria-expanded")).toBe("false");
    fireEvent.click(card());
    expect(card().getAttribute("aria-expanded")).toBe("true");

    rerender(<TimelineView items={items} />);
    fireEvent.click(runToggle());
    expect(card().getAttribute("aria-expanded")).toBe("true");
    expect(screen.getByText("live thought")).toBeTruthy();
  });

  it("streaming items join the same work block — first chunk lands in a wrapper immediately", () => {
    setUserSettings({ "display.expand_working_block": true });
    render(
      <TimelineView
        turnActive
        items={[
          makeItem({ item_id: "1.0", kind: "agent_reasoning", payload: "t1-done" }),
          makeItem({ item_id: "1.1", kind: "agent_code", payload: "c1-live" }),
        ]}
      />,
    );
    const runHeader = runToggle();
    expect(runHeader.getAttribute("aria-expanded")).toBe("true");
    expect(screen.getAllByTestId("turn-toggle")).toHaveLength(1);
    expect(screen.getAllByTestId("card-toggle")).toHaveLength(2);
    revealCollapsedCards();
    expect(screen.getByText("t1-done")).toBeTruthy();
    expect(screen.getByTestId("python-code").textContent).toBe("c1-live");
  });

  it("streaming items are always groupable — no peeling, all in one work block", () => {
    setUserSettings({ "display.expand_working_block": true });
    render(
      <TimelineView
        turnActive
        items={[
          makeItem({ item_id: "1.0", kind: "agent_reasoning", payload: "t1" }),
          makeItem({ item_id: "1.1", kind: "agent_code", payload: "c1" }),
          makeItem({ item_id: "1.2", kind: "agent_reasoning", payload: "t2-live" }),
        ]}
      />,
    );
    const runHeader = runToggle();
    expect(runHeader.getAttribute("aria-expanded")).toBe("true");
    expect(screen.getAllByTestId("turn-toggle")).toHaveLength(1);
    expect(screen.getAllByTestId("card-toggle")).toHaveLength(3);
    revealCollapsedCards();
    expect(screen.getByText("t1")).toBeTruthy();
    expect(screen.getByText("t2-live")).toBeTruthy();
  });

  it("settled runs start collapsed (toggle dim, inner rows not mounted)", () => {
    render(
      <TimelineView
        items={[
          makeItem({ item_id: "1.0", kind: "agent_reasoning", payload: "think" }),
          makeItem({ item_id: "1.1", kind: "agent_code", payload: "x=1" }),
        ]}
      />,
    );
    const runHeader = runToggle();
    expect(runHeader.getAttribute("aria-expanded")).toBe("false");
    expect(screen.queryByTestId("python-code")).toBeNull();
  });

  it("turnActive → the live trailing turn opens its items like a finished turn: only agent_chat", () => {
    setUserSettings({ "display.expand_working_block": true });
    render(
      <TimelineView
        turnActive
        items={[
          makeItem({ item_id: "1.0", kind: "agent_reasoning", payload: "finished-thought" }),
          makeItem({ item_id: "1.1", kind: "agent_chat", payload: "finished-internal-note", user_facing: false }),
          makeItem({ item_id: "2.0", kind: "inbound_chat", source: "user", payload: "go" }),
          makeItem({ item_id: "2.1", kind: "agent_chat", payload: "opening-reply", user_facing: true }),
          makeItem({ item_id: "3.0", kind: "agent_reasoning", payload: "live-thought" }),
          makeItem({ item_id: "3.1", kind: "agent_code", payload: "live_code = 1" }),
          makeItem({ item_id: "3.2", kind: "code_output", payload: "live-output" }),
        ]}
      />,
    );
    const turns = screen.getAllByTestId("turn-toggle");
    expect(turns).toHaveLength(2);
    expect(turns[0].getAttribute("aria-expanded")).toBe("false");
    expect(turns[1].getAttribute("aria-expanded")).toBe("true");
    expect(screen.queryByText("live-thought")).toBeNull();
    expect(screen.queryByTestId("python-code")).toBeNull();
    expect(screen.queryByText("live-output")).toBeNull();

    fireEvent.click(turns[0]);
    expect(screen.queryByText("finished-thought")).toBeNull();
    expect(screen.getByText("finished-internal-note")).toBeTruthy();
  });

  it("interrupted items stay in the work block — not peeled out", () => {
    render(
      <TimelineView
        items={[
          makeItem({ item_id: "1.0", kind: "agent_reasoning", payload: "t1" }),
          makeItem({ item_id: "1.1", kind: "agent_code", payload: "c1" }),
          makeItem({
            item_id: "1.2",
            kind: "agent_reasoning",
            payload: "t2-cut",
            partial: true,
            interrupted: true,
          }),
        ]}
      />,
    );
    revealCollapsedCards();
    const runHeader = runToggle();
    expect(runHeader.getAttribute("aria-expanded")).toBe("true");
    expect(screen.getByText(/t2-cut/)).toBeTruthy();
    expect(screen.queryByText(/reconnects resume receiving/)).toBeNull();
  });

  it("a turn block carries a stable data-item-id (its first member id)", () => {
    const { container } = render(
      <TimelineView
        items={[
          makeItem({ item_id: "3.0", kind: "agent_reasoning", payload: "r" }),
          makeItem({ item_id: "3.1", kind: "agent_code", payload: "x=1" }),
        ]}
      />,
    );
    const wrapper = container.querySelector('[data-item-id="3.0"]');
    expect(wrapper).toBeTruthy();
    revealCollapsedCards();
    expect(wrapper?.textContent).toContain("1 turn");
    expect(wrapper?.querySelector('[data-expanded="true"]')).toBeTruthy();
    expect(screen.getByTestId("python-code").textContent).toBe("x=1");
  });

  it("a turn block also stamps data-turn-member-ids for EVERY member, surviving a run-extending load-older prepend", () => {
    const { container, rerender } = render(
      <TimelineView
        items={[
          makeItem({ item_id: "3.0", kind: "agent_reasoning", payload: "r" }),
          makeItem({ item_id: "3.1", kind: "agent_code", payload: "x=1" }),
        ]}
      />,
    );
    expect(container.querySelector('[data-item-id="3.0"]')).toBeTruthy();

    rerender(
      <TimelineView
        items={[
          makeItem({ item_id: "2.0", kind: "agent_reasoning", payload: "older" }),
          makeItem({ item_id: "3.0", kind: "agent_reasoning", payload: "r" }),
          makeItem({ item_id: "3.1", kind: "agent_code", payload: "x=1" }),
        ]}
      />,
    );
    expect(container.querySelector('[data-item-id="2.0"]')).toBeTruthy();
    const run = container.querySelector('[data-turn-member-ids~="3.0"]');
    expect(run).toBeTruthy();
    expect(run?.getAttribute("data-turn-member-ids")).toBe("2.0 3.0 3.1");
  });

  it("clicking the active turn header toggles expansion", () => {
    setUserSettings({ "display.expand_working_block": true });
    render(
      <TimelineView
        turnActive
        items={[
          makeItem({ item_id: "1.0", kind: "agent_reasoning", payload: "think" }),
          makeItem({ item_id: "1.1", kind: "agent_code", payload: "x=1" }),
        ]}
      />,
    );
    const runHeader = runToggle();
    expect(runHeader.getAttribute("aria-expanded")).toBe("true");
    expect(screen.getAllByTestId("card-toggle")).toHaveLength(2);

    fireEvent.click(runToggle());
    expect(runHeader.getAttribute("aria-expanded")).toBe("false");
    expect(screen.queryByTestId("card-toggle")).toBeNull();

    fireEvent.click(runToggle());
    expect(runHeader.getAttribute("aria-expanded")).toBe("true");
    expect(screen.getAllByTestId("card-toggle")).toHaveLength(2);
  });

  it("collapse pinned mid-stream survives the turn going idle, then a click expands", () => {
    setUserSettings({ "display.expand_working_block": true });
    const items = [
      makeItem({ item_id: "1.0", kind: "agent_reasoning", payload: "think" }),
      makeItem({ item_id: "1.1", kind: "agent_code", payload: "x=1" }),
    ];
    const { rerender } = render(<TimelineView turnActive items={items} />);
    const runHeader = runToggle();
    expect(runHeader.getAttribute("aria-expanded")).toBe("true");

    fireEvent.click(runToggle());
    expect(runHeader.getAttribute("aria-expanded")).toBe("false");

    rerender(<TimelineView items={items} />);
    expect(runToggle().getAttribute("aria-expanded")).toBe("false");

    fireEvent.click(runToggle());
    expect(runToggle().getAttribute("aria-expanded")).toBe("true");
  });

  it("within an active expanded turn, every sub-item has its header and opens on click (not just last)", () => {
    setUserSettings({ "display.expand_working_block": true });
    render(
      <TimelineView
        turnActive
        items={[
          makeItem({ item_id: "1.0", kind: "agent_reasoning", payload: "think-first" }),
          makeItem({ item_id: "1.1", kind: "agent_code", payload: "code-mid" }),
          makeItem({ item_id: "1.2", kind: "agent_reasoning", payload: "think-last" }),
        ]}
      />,
    );
    const runHeader = runToggle();
    expect(runHeader.getAttribute("aria-expanded")).toBe("true");
    expect(screen.getAllByTestId("card-toggle")).toHaveLength(3);
    expect(screen.queryByText("think-first")).toBeNull();
    revealCollapsedCards();
    expect(screen.getByText("think-first")).toBeTruthy();
    expect(screen.getByTestId("python-code").textContent).toBe("code-mid");
    expect(screen.getByText("think-last")).toBeTruthy();
  });

  it("preserves the mounted TurnBlock DOM instance and manual override across front trimming and older-page prepends", () => {
    setUserSettings({ "display.expand_working_block": true });
    const { container, rerender } = render(
      <TimelineView
        turnActive
        threadKey="1"
        items={[
          makeItem({ item_id: "1.0", kind: "agent_reasoning", payload: "step-1" }),
          makeItem({ item_id: "1.1", kind: "agent_code", payload: "x = 1" }),
          makeItem({ item_id: "1.2", kind: "code_output", payload: "out-1" }),
        ]}
      />,
    );

    const initialTurn = container.querySelector('[data-live-activity-window="true"]');
    const rowFor = (id: string) =>
      container.querySelector<HTMLElement>(`.timeline-item[data-item-id="${id}"]`)?.parentElement ?? null;
    const initialRow = rowFor("1.1");
    expect(initialTurn).not.toBeNull();
    expect(initialTurn?.getAttribute("data-item-id")).toBe("1.0");
    expect(initialRow).not.toBeNull();

    rerender(
      <TimelineView
        turnActive
        threadKey="1"
        items={[
          makeItem({ item_id: "1.1", kind: "agent_code", payload: "x = 1" }),
          makeItem({ item_id: "1.2", kind: "code_output", payload: "out-1" }),
          makeItem({ item_id: "1.3", kind: "agent_reasoning", payload: "step-2" }),
        ]}
      />,
    );
    expect(container.querySelector('[data-live-activity-window="true"]')).toBe(initialTurn);
    expect(rowFor("1.1")).toBe(initialRow);
    expect(initialTurn?.getAttribute("data-item-id")).toBe("1.1");
    expect(initialTurn?.getAttribute("data-turn-id")).toBe("1.1");

    fireEvent.click(runToggle());
    expect(runToggle().getAttribute("aria-expanded")).toBe("false");

    rerender(
      <TimelineView
        turnActive
        threadKey="1"
        items={[
          makeItem({ item_id: "1.2", kind: "code_output", payload: "out-1" }),
          makeItem({ item_id: "1.3", kind: "agent_reasoning", payload: "step-2" }),
          makeItem({ item_id: "1.4", kind: "agent_code", payload: "x = 2" }),
        ]}
      />,
    );
    expect(container.querySelector('[data-live-activity-window="true"]')).toBe(initialTurn);
    expect(runToggle().getAttribute("aria-expanded")).toBe("false");

    rerender(
      <TimelineView
        turnActive
        threadKey="1"
        items={[
          makeItem({ item_id: "0.5", kind: "agent_reasoning", payload: "older-step" }),
          makeItem({ item_id: "1.2", kind: "code_output", payload: "out-1" }),
          makeItem({ item_id: "1.3", kind: "agent_reasoning", payload: "step-2" }),
          makeItem({ item_id: "1.4", kind: "agent_code", payload: "x = 2" }),
        ]}
      />,
    );
    expect(container.querySelector('[data-live-activity-window="true"]')).toBe(initialTurn);
    expect(initialTurn?.getAttribute("data-item-id")).toBe("0.5");
    expect(runToggle().getAttribute("aria-expanded")).toBe("false");
  });
});
