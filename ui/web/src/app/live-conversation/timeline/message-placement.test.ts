import { describe, expect, it } from "vitest";

import type { BackendTimelineItem } from "@/lib/contracts/types";

import { placeMessages } from "./message-placement";

const at = (second: number) => `2026-12-21T00:00:${String(second).padStart(2, "0")}Z`;

function item(id: string, second: number, extra: Partial<BackendTimelineItem> = {}): BackendTimelineItem {
  return { item_id: id, kind: "reasoning", status: "completed", source: null, payload: id, created_at: at(second), show_timestamp: true, inbound_id: null, ...extra };
}

const unread = (second: number) =>
  item("message", second, { kind: "user_message", status: "pending", source: "user", browser_send_id: "web-send:a" });

const ids = (rows: readonly BackendTimelineItem[]) => rows.map((row) => row.item_id);

describe("placeMessages", () => {
  it("waits behind a turn that began before the message, and lists it once that turn is over", () => {
    const rows = [item("work-1", 1, { turn_id: "t1" }), unread(2), item("work-2", 3, { turn_id: "t1" })];
    const busy = placeMessages(rows, [], Date.parse(at(1)));
    expect([ids(busy.items), busy.waiting.length]).toEqual([["work-1", "work-2"], 1]);
    // It stands after that whole turn, where the host puts it when the next turn reads it.
    expect(ids(placeMessages(rows, [], null).items)).toEqual(["work-1", "work-2", "message"]);
  });

  it("keeps a waiting peer beyond the work and a waiting user in the dock", () => {
    const first = { ...unread(0), item_id: "first", inbound_id: 1 };
    const second = { ...unread(2), item_id: "second", inbound_id: 2 };
    const peer = item("peer", 3, { kind: "system_note", note_type: "peer_message", inbound_id: 3, status: "pending" });
    const preview = item("preview:work", 1, { turn_id: "t1" });
    const placed = placeMessages([first, second, peer, preview], [], Date.parse(at(1)), [1]);
    expect(ids(placed.items)).toEqual(["first", "preview:work", "peer"]);
    expect(placed.items.at(-1)?.waiting_input).toBe(true);
    expect(placed.waiting.map(({ id }) => id)).toEqual([2]);
  });

  it("lists a message ahead of the turn it caused", () => {
    const rows = [unread(2), item("work", 3, { turn_id: "t1" })];
    const placed = placeMessages(rows, [], Date.parse(at(3)));
    expect([ids(placed.items), placed.waiting.length]).toEqual([["message", "work"], 0]);
  });
});
