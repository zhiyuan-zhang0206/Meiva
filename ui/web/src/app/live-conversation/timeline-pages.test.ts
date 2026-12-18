import { describe, expect, it, vi } from "vitest";

import { readLiveTimeline, type LiveTimelinePage } from "@/lib/transport/host/live-wire";

import producer from "./fixtures/live-timeline-cli-turns.json";
import { currentTimelineItems, liveEntries } from "./timeline";

// The fixture is the host's own timeline output (`test_cli_turn_timeline.py` keeps it current): rows
// one, two, three; a CLI turn before any input, one after row one and one after row three; read newest
// first two rows a page, so the first page boundary lands right after row three's CLI turn.
const [newest, oldest] = producer.pages;
const agent = "018f4a49-52fd-7afd-8291-c1e0ec45a121";

function readBoth(report = vi.fn()): LiveTimelinePage[] {
  const first = readLiveTimeline(newest, null, report);
  return [first, readLiveTimeline(oldest, first.next_before_id, report)];
}

function said(pages: readonly LiveTimelinePage[]): string[] {
  return liveEntries(pages).map((entry) => entry.entry_kind === "cli_turn" ? entry.reply ?? "" : entry.input);
}

describe("live Chat timeline pages from the host", () => {
  it("shows each CLI turn once, right after the row it follows, across a page boundary", () => {
    const report = vi.fn();
    const pages = readBoth(report);
    expect(report).not.toHaveBeenCalled();
    expect(pages.map((page) => page.next_before_id)).toEqual([2, null]);
    expect(said(pages)).toEqual([
      "answer before any input", "one", "answer after one", "two", "three", "answer after three",
    ]);
    const items = currentTimelineItems(pages, liveEntries(pages), "unavailable", agent);
    expect(new Set(items.map((item) => item.item_id)).size).toBe(items.length);
    expect(items.filter((item) => item.kind === "agent_chat").map((item) => item.payload))
      .toEqual(expect.arrayContaining(["answer before any input", "answer after one", "answer after three"]));
  });

  it("reads a row from a peer agent that has a label and no number", () => {
    const pages = readBoth();
    const two = liveEntries(pages).find((entry) => entry.input === "two");
    expect(two).toMatchObject({ input_sender_label: "Peer", input_source: "other" });
    expect(two).not.toHaveProperty("input_sender_alias");
    const items = currentTimelineItems(pages, liveEntries(pages), "unavailable", agent);
    const sent = items.find((item) => item.kind === "inbound_chat" && item.payload === "two");
    expect(sent?.source).toBe("agent:018f4a49-52fd-7afd-8291-c1e0ec45a122?label=Peer");
  });

  it("reads a row and a CLI turn that carry a field from a newer host", () => {
    const [three, two] = newest.entries;
    const newer = {
      ...three, from_newer_host: 1, cli_turns: (three.cli_turns ?? []).map((cli) => ({ ...cli, from_newer_host: 1 })),
    };
    const report = vi.fn();
    const page = readLiveTimeline({ ...newest, entries: [newer, two], from_newer_host: 1 }, null, report);
    expect(report).not.toHaveBeenCalled();
    expect(said([page])).toEqual(["two", "three", "answer after three"]);
  });

  it("skips and reports a row it cannot read instead of failing the conversation", () => {
    const [three, two] = newest.entries;
    // The shape that blanked agent 2697: a CLI turn that borrowed the inbox id of the row it follows.
    const borrowed = { entry_kind: "cli_turn", inbox_id: three.inbox_id, generation: 0, status: "completed", input: "", reply: "x" };
    const unknown = { ...two, inbox_id: 9, entry_kind: "future_kind" };
    const report = vi.fn();
    const page = readLiveTimeline({ ...newest, entries: [unknown, three, borrowed, two] }, null, report);
    expect(said([page])).toEqual(["two", "three", "answer after three"]);
    expect(report).toHaveBeenCalledTimes(2);

    const badTurn = { ...three, cli_turns: (three.cli_turns ?? []).map((cli) => ({ ...cli, reply_created_at: "later" })) };
    const kept = readLiveTimeline({ ...newest, entries: [badTurn, two] }, null, report);
    expect(said([kept])).toEqual(["two", "three"]);
    expect(report).toHaveBeenCalledTimes(3);
  });
});
