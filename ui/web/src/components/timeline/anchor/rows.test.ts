import { describe, expect, it } from "vitest";

import type { BackendTimelineItem } from "@/lib/contracts/types";

import { identify, locate, rankOf, type RowIdentity } from "./rows";

function row(id: string, extra: Partial<BackendTimelineItem> = {}): BackendTimelineItem {
  return { item_id: id, kind: "assistant_message", payload: `Row ${id}`, source: null, created_at: null, inbound_id: null, show_timestamp: false, ...extra };
}

describe("identify", () => {
  it("carries the loaded row's locator and coordinate", () => {
    expect(identify({ itemId: "3.2", rank: 0 }, [row("3.2", { reading_locator: "loc-3" })])).toMatchObject({
      row: { itemId: "3.2", rank: 0 },
      locator: "loc-3",
      coordinate: { rank: 0, msg: 3, block: 2 },
      content: { kind: "assistant_message" },
    });
  });

  it("keeps only the row when it is not loaded at that rank, or its locator is empty", () => {
    expect(identify({ itemId: "3.0", rank: 1 }, [row("3.0", { reading_locator: "loc-3" })])).toEqual({ row: { itemId: "3.0", rank: 1 } });
    const blank = identify({ itemId: "3.0", rank: 0 }, [row("3.0", { reading_locator: "" })]);
    expect(blank.locator).toBeUndefined();
    expect(blank.coordinate).toEqual({ rank: 0, msg: 3, block: 0 });
  });
});

describe("locate", () => {
  const identity = (extra: Partial<RowIdentity> = {}): RowIdentity => ({ row: { itemId: "3.0", rank: 0 }, ...extra });

  it("prefers the exact id and rank over every other match", () => {
    const named = identity({ locator: "loc-elsewhere", coordinate: { rank: 0, msg: 9, block: 0 } });
    const rows = [row("9.0"), row("7.0", { reading_locator: "loc-elsewhere" }), row("3.0")];
    expect(locate(named, rows)).toBe(named.row);
  });

  it("then follows the reading locator, ahead of the same id at another rank", () => {
    const rows = [row("s1.cp.3.0"), row("s2.cp.1.0", { reading_locator: "loc-3" })];
    expect(locate(identity({ locator: "loc-3" }), rows)).toEqual({ itemId: "s2.cp.1.0", rank: 2 });
  });

  it("never matches an id at another rank: a compact's new segment reuses message numbers", () => {
    const reused = [row("3.0", { payload: "a different message" })];
    expect(locate(identity({ row: { itemId: "3.0", rank: 1 }, content: { kind: "assistant_message", payload: "mine" } }), reused)).toBeNull();
  });

  it("then the row's content, nearest to its coordinate when the text repeats", () => {
    const mine = { kind: "assistant_message", payload: "mine" };
    const rows = [row("s1.cp.2.0", { payload: "mine" }), row("s1.cp.9.0", { payload: "mine" }), row("3.0", { payload: "other" })];
    expect(locate(identity({ row: { itemId: "3.0", rank: 1 }, content: mine, coordinate: { rank: 1, msg: 3, block: 0 } }), rows))
      .toEqual({ itemId: "s1.cp.2.0", rank: 1 });
  });

  it("names no row by a repeated text without a coordinate to choose by", () => {
    const rows = [row("4.0", { payload: "continue" }), row("8.0", { payload: "continue" })];
    expect(locate(identity({ row: { itemId: "3.0", rank: 1 }, content: { kind: "assistant_message", payload: "continue" } }), rows)).toBeNull();
  });

  it("then the compact coordinate", () => {
    const rows = [row("s1.cp.2.0"), row("s1.cp.2.1")];
    expect(locate(identity({ coordinate: { rank: 1, msg: 2, block: 1 } }), rows)).toEqual({ itemId: "s1.cp.2.1", rank: 1 });
  });

  it("keeps the whole-turn flag on a relocated row", () => {
    const turn: RowIdentity = { row: { itemId: "3.0", rank: 0, turn: true }, locator: "loc-3" };
    expect(locate(turn, [row("s1.cp.3.0", { reading_locator: "loc-3" })])).toEqual({ itemId: "s1.cp.3.0", rank: 1, turn: true });
  });

  it("never lands on a pending or marker row", () => {
    const rows = [row("_pending-1", { reading_locator: "loc-3" }), row("_marker")];
    expect(locate(identity({ locator: "loc-3" }), rows)).toBeNull();
    expect(locate({ row: { itemId: "_marker", rank: 0 } }, rows)).toBeNull();
  });

  it("answers null when the loaded rows do not hold it", () => {
    expect(locate(identity({ locator: "loc-3", coordinate: { rank: 0, msg: 3, block: 0 } }), [row("4.0"), row("5.0")])).toBeNull();
  });
});

describe("rankOf", () => {
  it("reads the rank in the row's id", () => {
    expect(rankOf(row("s2.cp.4.0"))).toBe(2);
    expect(rankOf(row("4.0"))).toBe(0);
  });
});
