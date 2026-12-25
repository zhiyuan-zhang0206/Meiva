import { act, cleanup } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { TimelineView } from "@/components/timeline";
import { useLocalSends } from "@/lib/state/local-sends";
import { createLiveChatClient, type LiveChatFrame } from "@/lib/transport/host/live";
import type { LiveChatAgent, TimelineItemV4, TimelinePageV4 } from "@/lib/transport/host/live-wire";
import { noAgentList } from "@/lib/transport/host/tests/agent-list";
import { PageProvider, WallClockProvider } from "@/lib/transport/transport-context";
import { fakePagePort } from "@/test-support/page";
import { renderWithBrowser } from "@/test-support/render";

import { useLiveConversation } from "../view";

const AGENT = "0190a000-0000-7000-8000-00000045a121";
const SEND = "00000000-0000-4000-8000-00000000000a";
const T0 = Date.parse("2026-12-21T00:00:00Z");
const TICK_MS = 100;
const port = fakePagePort();

type Step = readonly [atMs: number, frame: LiveChatFrame];
type ItemFields = Partial<TimelineItemV4> & Pick<TimelineItemV4, "item_id" | "kind">;

const iso = (atMs: number) => new Date(T0 + atMs).toISOString();

// The Host's table: a row keeps its place, and a message moves to the end when it is read.
let rev = 0;
const places = new Map<string, string>();
const table = new Map<string, TimelineItemV4>();
/** What a page that opens now gets. */
const pageNow = (run: Partial<TimelinePageV4>): Partial<TimelinePageV4> => ({
  items: [...table.values()].sort((a, b) => Number(a.seq) - Number(b.seq)), head_seq: String(rev), head_rev: String(rev), ...run,
});
function stored(frame: LiveChatFrame): LiveChatFrame {
  if (frame.type !== "item_upsert") return frame;
  rev += 1;
  const { item } = frame;
  const read = item.kind === "user_message" && item.status === "completed";
  const seq = read ? String(rev) : places.get(item.item_id) ?? String(rev);
  places.set(item.item_id, seq);
  const row = { ...item, seq, rev: String(rev) };
  table.set(item.item_id, row);
  return { ...frame, rev: String(rev), item: row };
}
function row({ ended_at, ...fields }: ItemFields): Extract<LiveChatFrame, { type: "item_upsert" }> {
  const item: TimelineItemV4 = {
    seq: "0", rev: "0", status: "completed", payload: "", show_timestamp: true,
    body_state: "available", meta: {}, ...fields, ...(ended_at ? { ended_at } : {}),
  };
  return { type: "item_upsert", rev: "0", item };
}
const message = (status: "pending" | "completed", readAt?: number) => row({
  item_id: "inbox:7", kind: "user_message", status, source: "user", inbox_id: 7, payload: "go",
  created_at: iso(150), ended_at: readAt === undefined ? undefined : iso(readAt),
  meta: { browser_send_id: `web-send:${SEND}` },
});
const running = (startedAt?: number, turn: string | null = "t"): LiveChatFrame => ({
  type: "run_state", run_status: "running", active_turn_id: turn,
  ...(startedAt === undefined ? {} : { turn_started_at: iso(startedAt) }),
});
const idle: LiveChatFrame = { type: "run_state", run_status: "idle", active_turn_id: null };
const thinking = (startedAt: number, endedAt?: number) => row({
  item_id: "work:reasoning:1", kind: "reasoning", turn_id: "t", payload: "Looking at it",
  status: endedAt === undefined ? "streaming" : "completed",
  started_at: iso(startedAt), ended_at: endedAt === undefined ? undefined : iso(endedAt),
});
const tool = (startedAt: number) => row({
  item_id: "work:tool_call:1", kind: "tool_call", turn_id: "t", source: "shell", payload: "ls",
  started_at: iso(startedAt), ended_at: iso(startedAt + 200),
});
// The Host keeps when the first text appeared; `created_at` becomes the time the reply was complete.
const reply = (at: number, payload: string, completeAt?: number, block = 1) => row({
  item_id: `work:assistant_message:${block}`, kind: "assistant_message", turn_id: "t", payload,
  status: completeAt === undefined ? "streaming" : "completed",
  created_at: iso(completeAt ?? at), started_at: iso(at), meta: { reply_mode: "naive" },
});

const REPLY_AT = 6_000;
const DONE_AT = 7_500;
const answer: readonly Step[] = [
  [REPLY_AT, reply(REPLY_AT, "")],
  [REPLY_AT + 100, reply(REPLY_AT, "Here is")],
  [DONE_AT - 500, reply(REPLY_AT, "Here is the answer", DONE_AT - 500)],
  [DONE_AT, idle],
];

// What the Host sends for one turn, in the order each harness makes it happen.
const TURNS: Record<string, readonly Step[]> = {
  // The CLI echoes the input at once, so the message is read as the turn opens.
  "Claude Code": [
    [200, message("pending")], [1_600, running()], [1_700, running(1_600)], [1_800, message("completed", 1_700)],
    [3_400, thinking(1_600)], [5_000, thinking(1_600, 5_000)], ...answer,
  ],
  // The turn opens on the server's answer, and the input is confirmed by a later item.
  Codex: [
    [200, message("pending")], [1_300, running()], [1_400, running(1_300)],
    [2_600, message("completed", 2_500)], [3_300, tool(2_500)], ...answer,
  ],
  // The input is confirmed from the record, which also has the first step.
  Antigravity: [
    [200, message("pending")], [1_300, running()], [1_400, running(1_300)],
    [3_100, message("completed", 3_000)], [3_200, thinking(2_900)], [5_000, thinking(2_900, 5_000)], ...answer,
  ],
  // The loop reports whole messages, each with its own span, and may answer without a step.
  Meiva: [
    [200, message("pending")], [1_100, running()], [1_150, running(1_100)], [1_200, message("completed", 1_150)],
    ...answer,
  ],
  // An attached session: seen at work first, then recorded with a later start.
  "attached session": [
    [200, message("pending")], [2_000, running(1_900, null)], [4_000, message("completed")],
    [4_000, running(3_300, null)], [4_100, thinking(3_300, 3_900)], ...answer,
  ],
};

// One look at the record can show Antigravity's step first. The Host then puts the message below it.
const ALL_TURNS: typeof TURNS = {
  ...TURNS,
  "Antigravity, step first": [
    [200, message("pending")], [1_300, running()], [1_400, running(1_300)],
    [3_200, thinking(2_900)], [4_200, message("completed", 4_100)], ...answer,
  ],
};

interface Sample { readonly at: number; readonly rows: readonly Element[]; readonly labels: readonly string[]; readonly worked: readonly string[] }

function openConversation(skewMs: number, page: Partial<TimelinePageV4> = {}) {
  const agent: LiveChatAgent = {
    agent: AGENT, node: "node", harness: "claude_code", alias: "42", capabilities: { stop: true, attachments: true },
  };
  const scope = { roster: { agents: [agent], unavailableHosts: [], pendingHosts: [], hosts: {}, carried: new Set<never>() } };
  const stream: { emit?: (frame: LiveChatFrame) => void } = {};
  const client = createLiveChatClient(
    () => scope,
    (path) => {
      if (path.includes("/questions")) return Promise.resolve({ open: [] });
      if (path.includes("/steps")) return Promise.resolve({ goal: null, steps: [], updated_at: null, max_visible_items: 6 });
      if (path.includes("/timeline?")) {
        return Promise.resolve({
          head_seq: "0", head_rev: "0", items: [], next_before_seq: null, next_after_seq: null,
          active_turn_id: null, run_status: "idle", server_now: new Date(Date.now()).toISOString(), ...page,
        });
      }
      return new Promise<never>(() => undefined);
    },
    (_path, signal, emit) => {
      stream.emit = emit;
      return new Promise<void>((resolve) => signal.addEventListener("abort", () => resolve(), { once: true }));
    },
    noAgentList,
  );
  let conversation: ReturnType<typeof useLiveConversation> | undefined;
  function Page() {
    const current = useLiveConversation(agent, client);
    conversation = current;
    return (
      <TimelineView
        items={current.items}
        turnActive={current.hasActiveWork}
        activeTurnStartedAt={current.activeTurnStartedAt}
        serverClockOffsetMs={current.serverClockOffsetMs}
        loading={current.loading}
      />
    );
  }
  const view = renderWithBrowser(
    <PageProvider page={port}>
      <WallClockProvider wallNow={() => Date.now() + skewMs}>
        <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><Page /></QueryClientProvider>
      </WallClockProvider>
    </PageProvider>,
  );
  const sample = (): Sample => {
    const rows = [...view.container.querySelectorAll("[data-live-activity-window]")];
    const worked = [...view.container.querySelectorAll("[data-turn-id]:not([data-live-activity-window])")]
      .map((el) => el.textContent).filter((text) => text.startsWith("Worked"));
    return { at: Date.now() - T0, rows, labels: rows.map((el) => el.textContent), worked };
  };
  return { stream, sample, close: () => view.unmount(), conversation: () => conversation };
}

const advance = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
type Opened = ReturnType<typeof openConversation>;
async function receive(page: Opened, frame: LiveChatFrame) {
  page.stream.emit?.(stored(frame));
  await advance(0);
}

async function playTurn(steps: readonly Step[], skewMs = 0, until = DONE_AT + 500): Promise<Sample[]> {
  const page = openConversation(skewMs);
  await vi.waitFor(async () => { await advance(0); expect(page.stream.emit).toBeDefined(); });
  vi.setSystemTime(T0);
  act(() => { void page.conversation()?.submit("go", [], SEND); });
  const samples = [page.sample()];
  for (let at = TICK_MS; at <= until; at += TICK_MS) {
    await advance(TICK_MS);
    for (const [due, frame] of steps) {
      if (due <= at - TICK_MS || due > at) continue;
      await receive(page, frame);
      samples.push(page.sample());
    }
    samples.push(page.sample());
  }
  return samples;
}

const secondsOf = (label: string) => label === "Working" ? 0 : Number(/^Work(?:ing|ed) for (\d+)s$/.exec(label)?.[1]);

beforeEach(() => {
  vi.useFakeTimers({ now: T0 - 5_000 });
  rev = 0;
  places.clear();
  table.clear();
});
afterEach(() => {
  useLocalSends.getState().clear();
  vi.useRealTimers();
});

describe("the Working row of a turn", () => {
  // The browser's clock is right, a minute and a half slow, or as much fast.
  it.each(Object.entries(ALL_TURNS).flatMap(([name, steps]) => [0, -90_000, 90_000].map((skew) => [name, skew, steps] as const)),
  )("%s, clock off by %i ms: says Working, then only counts up, in one row until the reply", async (_name, skewMs, steps) => {
    const samples = await playTurn(steps, skewMs);
    const waiting = samples.filter(({ at }) => at < REPLY_AT);
    expect(waiting.map(({ labels }) => labels.length)).toEqual(waiting.map(() => 1));
    expect(new Set(waiting.map(({ rows }) => rows[0])).size).toBe(1);

    const labels = waiting.map(({ labels: [label] }) => label);
    expect(labels[0]).toBe("Working");
    const seconds = labels.map(secondsOf);
    expect(seconds).toEqual([...seconds].sort((a, b) => a - b));
    // It counts from the send: never stuck, never ahead.
    for (const [index, { at }] of waiting.entries()) {
      expect(Math.abs(seconds[index] - at / 1_000)).toBeLessThan(1.2);
    }
  });

  it.each(Object.entries(ALL_TURNS))("%s: no Working row stands beside a reply, streaming or done", async (_name, steps) => {
    const samples = await playTurn(steps);
    const replying = samples.filter(({ at }) => at >= REPLY_AT + 200);
    expect(replying.length).toBeGreaterThan(10);
    expect(replying.flatMap(({ labels }) => labels)).toEqual([]);
  });

  async function reopen(page: Partial<TimelinePageV4>, skewMs = 0): Promise<Sample> {
    cleanup();
    const opened = openConversation(skewMs, page);
    await vi.waitFor(async () => { await advance(0); expect(opened.stream.emit).toBeDefined(); });
    const shown = opened.sample();
    opened.close();
    return shown;
  }

  it.each(Object.entries(TURNS).flatMap(([name, steps]) => [0, -90_000, 90_000].map((skew) => [name, skew, steps] as const)),
  )("%s, clock off by %i ms: Worked goes on from the last Working, also after a reload", async (name, skewMs, steps) => {
    const samples = await playTurn(steps, skewMs);
    const last = samples.findLast(({ labels }) => labels.length > 0)?.labels.map(secondsOf)[0] ?? NaN;
    const settled = samples.slice(samples.findLastIndex(({ labels }) => labels.length > 0) + 1);
    expect([5, 6]).toContain(last);
    if (name === "Meiva") {
      // It answered without a step, so there is no work to show.
      expect(settled.flatMap(({ worked }) => worked)).toEqual([]);
      return;
    }
    const worked = new Set(settled.flatMap((sample) => sample.worked));
    expect([...worked]).toEqual(["Worked for 6s"]);
    expect((await reopen(pageNow({}), skewMs)).worked).toEqual(["Worked for 6s"]);
  });

  it.each(Object.entries(TURNS))("%s: a reload during the turn shows the same seconds", async (_name, steps) => {
    const samples = await playTurn(steps, 0, 5_500);
    expect(samples.at(-1)?.labels).toEqual(["Working for 5s"]);
    expect((await reopen(pageNow({ run_status: "running", active_turn_id: "t", turn_started_at: iso(3_300) }))).labels)
      .toEqual(["Working for 5s"]);
  });

  it("counts each part of a turn on its own, the later one from the end of the reply above it", async () => {
    const second = row({ ...tool(4_500).item, item_id: "work:tool_call:2" });
    const samples = await playTurn([
      [200, message("pending")], [300, running(250)], [400, message("completed", 350)], [1_000, tool(700)],
      [2_000, reply(2_000, "First")], [3_000, reply(2_000, "First part", 3_000)],
      [4_600, second], [7_000, reply(7_000, "Second", undefined, 2)], [8_000, reply(7_000, "Second part", 8_000, 2)], [8_100, idle],
    ], 0, 8_500);
    const at = (ms: number) => samples.findLast((sample) => sample.at <= ms);
    expect(at(3_500)).toMatchObject({ labels: [], worked: ["Worked for 2s"] });
    expect(at(6_500)).toMatchObject({ labels: ["Working for 3s"], worked: ["Worked for 2s"] });
    expect(at(8_500)).toMatchObject({ labels: [], worked: ["Worked for 2s", "Worked for 4s"] });
    expect((await reopen(pageNow({}))).worked).toEqual(["Worked for 2s", "Worked for 4s"]);
  });

  it.each([
    ["before its first step", 1_700, []],
    ["after a first step that began late", 1_700, [tool(30_000)]],
    ["after its message waited in the queue", 30_000, [tool(31_000)]],
  ])("a page opened on a running turn %s shows the time since the message was submitted", async (_name, readAt, frames) => {
    vi.setSystemTime(T0 + 41_600);
    [message("completed", readAt), ...frames].forEach(stored);
    expect((await reopen(pageNow({ run_status: "running", active_turn_id: "t", turn_started_at: iso(readAt - 100) }))).labels)
      .toEqual(["Working for 41s"]);
  });
});
