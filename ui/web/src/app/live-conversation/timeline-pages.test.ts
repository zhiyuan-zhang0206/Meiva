import { describe, expect, it, vi } from "vitest";

import { readLiveTimeline, type LiveTimelinePage } from "@/lib/transport/host/live-wire";

import producer from "./fixtures/live-timeline-cli-turns.json";
import { currentTimelineItems, liveEntries } from "./timeline";

// The fixture is the host's own timeline output (`test_cli_turn_timeline.py` keeps it current): rows
// one, two, three and top-level CLI turns before any input, after row one and after row three; each
// page reads two newest-first rows with one opaque cursor.
const agent = "0190a000-0000-7eea-84ea-97c355b164a5";

function readAll(report = vi.fn()): LiveTimelinePage[] {
  const pages: LiveTimelinePage[] = [];
  let cursor: string | null = null;
  for (const page of producer.pages) {
    const parsed = readLiveTimeline(page, cursor, report);
    pages.push(parsed);
    if (parsed.next_cursor !== page.next_cursor) throw new Error("Fixture cursor mismatch.");
    cursor = parsed.next_cursor;
  }
  return pages;
}

function said(pages: readonly LiveTimelinePage[]): string[] {
  return liveEntries(pages).map((entry) => entry.entry_kind === "cli_turn" ? entry.reply ?? "" : entry.input);
}

describe("live Chat timeline pages from the host", () => {
  it("shows each CLI turn once, top-level, across page boundaries", () => {
    const report = vi.fn();
    const pages = readAll(report);
    expect(report).not.toHaveBeenCalled();
    expect(pages.map((page) => page.next_cursor)).toEqual([
      "seq1:3:0:0",
      "seq1:1:1:3",
      null,
    ]);
    expect(said(pages)).toEqual([
      "answer before any input", "one", "answer after one", "two", "three", "answer after three",
    ]);
    const items = currentTimelineItems(pages, liveEntries(pages), "unavailable", agent);
    expect(new Set(items.map((item) => item.item_id)).size).toBe(items.length);
    expect(items.filter((item) => item.kind === "agent_chat").map((item) => item.payload))
      .toEqual(expect.arrayContaining(["answer before any input", "answer after one", "answer after three"]));
  });

  it("reads a row from a peer agent that has a label and no number", () => {
    const pages = readAll();
    const two = liveEntries(pages).find((entry) => entry.entry_kind !== "cli_turn" && entry.input === "two");
    expect(two).toMatchObject({ input_sender_label: "Peer", input_source: "other" });
    expect(two).not.toHaveProperty("input_sender_alias");
    const items = currentTimelineItems(pages, liveEntries(pages), "unavailable", agent);
    const sent = items.find((item) => item.kind === "inbound_chat" && item.payload === "two");
    expect(sent?.source).toBe("agent:0190a000-0000-7484-873b-dc20576b7fed?label=Peer");
  });

  it("reads an inbox row and a CLI turn that carry a field from a newer host", () => {
    const [cli, three] = producer.pages[0].entries;
    const newerCli = { ...cli, from_newer_host: 1 };
    const newerRow = { ...three, from_newer_host: 1 };
    const report = vi.fn();
    const page = readLiveTimeline(
      { ...producer.pages[0], entries: [newerCli, newerRow], from_newer_host: 1 },
      null,
      report,
    );
    expect(report).not.toHaveBeenCalled();
    expect(said([page])).toEqual(["three", "answer after three"]);
  });

  it("skips and reports a row it cannot read instead of failing the conversation", () => {
    const [cli, three] = producer.pages[0].entries;
    // A CLI turn that borrowed an inbox id and has no publication key is rejected.
    const borrowed = { entry_kind: "cli_turn", inbox_id: three.inbox_id, status: "completed", input: "", reply: "x" };
    const unknown = { ...three, inbox_id: 9, entry_kind: "future_kind" };
    const report = vi.fn();
    const page = readLiveTimeline(
      { ...producer.pages[0], entries: [unknown, cli, borrowed, three] },
      null,
      report,
    );
    expect(said([page])).toEqual(["three", "answer after three"]);
    expect(report).toHaveBeenCalledTimes(2);

    const badTurn = { ...cli, reply_created_at: "later" };
    const kept = readLiveTimeline(
      { ...producer.pages[0], entries: [badTurn, three] },
      null,
      report,
    );
    expect(said([kept])).toEqual(["three"]);
    expect(report).toHaveBeenCalledTimes(3);
  });
});
