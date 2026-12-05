// Timeline reducer unit tests — pure function, no jsdom / RTL.

import { describe, expect, it } from "vitest";

import {
  parseItemId,
  parseItemIdParts,
  sortByItemId,
  standingHeadNoteIds,
} from "./timeline";
import type { BackendTimelineItem } from "../contracts/types";

let _id_counter_fix = 0;
function item(overrides: Partial<BackendTimelineItem>): BackendTimelineItem {
  return {
    item_id: `fix.${++_id_counter_fix}`,
    kind: "agent_chat",
    source: null,
    payload: "",
    created_at: "2026-01-01T00:00:00Z",
    inbound_id: null,
    show_timestamp: true,
    ...overrides,
  };
}

describe("standingHeadNoteIds", () => {
  it("returns the contiguous system_marker run right after 0.0", () => {
    const items = [
      item({ item_id: "0.0", kind: "system_prompt" }),
      item({ item_id: "1.0", kind: "system_marker", source: "exec_timeout" }),
      item({ item_id: "2.0", kind: "system_marker", source: "timezone" }),
      item({ item_id: "3.0", kind: "system_marker", source: "memory" }),
      item({ item_id: "4.0", kind: "system_marker", source: "agent_id" }),
      item({ item_id: "5.0", kind: "system_marker", source: "agent_memory" }),
      item({ item_id: "6.0", kind: "inbound_compact_summary" }),
    ];
    expect(standingHeadNoteIds(items)).toEqual(new Set(["1.0", "2.0", "3.0", "4.0", "5.0"]));
  });

  it("stops the run at the first non-marker (compact summary / real item)", () => {
    const items = [
      item({ item_id: "0.0", kind: "system_prompt" }),
      item({ item_id: "1.0", kind: "system_marker", source: "exec_timeout" }),
      item({ item_id: "2.0", kind: "inbound_compact_summary" }),
      // Mid-conversation markers are NOT head notes — they sit after real items.
      item({ item_id: "3.0", kind: "inbound_chat" }),
      item({ item_id: "4.0", kind: "system_marker", source: "memory" }),
    ];
    expect(standingHeadNoteIds(items)).toEqual(new Set(["1.0"]));
  });

  it("stops the run at an untagged marker (source=null catch-all rows are not head notes)", () => {
    // Pre-tag checkpoint rows / retired markers render as system_marker with
    // source=null via the catch-all. They are stale rows, not standing head
    // notes, and must end the run — otherwise old data would be re-attached
    // to every window and skipped in paging.
    const items = [
      item({ item_id: "0.0", kind: "system_prompt" }),
      item({ item_id: "1.0", kind: "system_marker", source: "exec_timeout" }),
      item({ item_id: "2.0", kind: "system_marker", source: null, payload: "legacy" }),
      item({ item_id: "3.0", kind: "system_marker", source: "memory" }),
    ];
    expect(standingHeadNoteIds(items)).toEqual(new Set(["1.0"]));
  });

  it("returns an empty set when there is no 0.0 prompt", () => {
    expect(
      standingHeadNoteIds([item({ item_id: "1.0", kind: "system_marker", source: "memory" })]),
    ).toEqual(new Set());
  });

  it("returns an empty set for an empty list", () => {
    expect(standingHeadNoteIds([])).toEqual(new Set());
  });

  it("does not treat historical segment head notes as current head notes", () => {
    const items = [
      item({ item_id: "s2.cpid2.0.0", kind: "system_prompt" }),
      item({ item_id: "s2.cpid2.1.0", kind: "system_marker", source: "exec_timeout" }),
      item({ item_id: "0.0", kind: "system_prompt" }),
      item({ item_id: "1.0", kind: "system_marker", source: "exec_timeout" }),
      item({ item_id: "2.0", kind: "system_marker", source: "memory" }),
      item({ item_id: "6.0", kind: "inbound_compact_summary" }),
    ];
    expect(standingHeadNoteIds(items)).toEqual(new Set(["1.0", "2.0"]));
  });

  it("returns external harness contiguous system_marker run right after h0.0", () => {
    const items = [
      item({ item_id: "h0.0", kind: "system_prompt" }),
      item({ item_id: "h1.0", kind: "system_marker", source: "exec_timeout" }),
      item({ item_id: "h2.0", kind: "system_marker", source: "timezone" }),
      item({ item_id: "h3.0", kind: "system_marker", source: "memory" }),
      item({ item_id: "h4.0", kind: "system_marker", source: "agent_id" }),
      item({ item_id: "h5.0", kind: "system_marker", source: "agent_memory" }),
      item({ item_id: "h1161.0", kind: "agent_chat" }),
    ];
    expect(standingHeadNoteIds(items)).toEqual(
      new Set(["h1.0", "h2.0", "h3.0", "h4.0", "h5.0"]),
    );
  });

  it("stops the run at lifecycle_* or unknown system_marker sources", () => {
    const items = [
      item({ item_id: "0.0", kind: "system_prompt" }),
      item({ item_id: "1.0", kind: "system_marker", source: "exec_timeout" }),
      item({ item_id: "2.0", kind: "system_marker", source: "lifecycle_resurrect" }),
      item({ item_id: "3.0", kind: "system_marker", source: "lifecycle_restart" }),
      item({ item_id: "4.0", kind: "system_marker", source: "impersonation" }),
      item({ item_id: "5.0", kind: "system_marker", source: "memory" }),
    ];
    expect(standingHeadNoteIds(items)).toEqual(new Set(["1.0"]));
  });
});

describe("parseItemId", () => {
  it("standard format '5.1' → [5, 1]", () => {
    expect(parseItemId("5.1")).toEqual([5, 1]);
  });

  it("multi-digit msg_idx '123.456' → [123, 456]", () => {
    expect(parseItemId("123.456")).toEqual([123, 456]);
  });

  it("msg_idx=0 '0.0' → [0, 0]", () => {
    expect(parseItemId("0.0")).toEqual([0, 0]);
  });

  it("ephemeral marker '_marker.xxx' → null", () => {
    expect(parseItemId("_marker.exec_start")).toBeNull();
    expect(parseItemId("_marker.compact_done")).toBeNull();
  });

  it("non-standard format → null", () => {
    expect(parseItemId("not-an-id")).toBeNull();
    expect(parseItemId("")).toBeNull();
    expect(parseItemId("a.b")).toBeNull();
  });

  it("more than three parts '1.2.3' → null", () => {
    expect(parseItemId("1.2.3")).toBeNull();
  });
});

describe("parseItemIdParts", () => {
  it("parses current ids without changing the legacy parser", () => {
    expect(parseItemIdParts("12.3")).toEqual({
      rank: 0,
      checkpointId: null,
      msg: 12,
      block: 3,
    });
    expect(parseItemId("12.3")).toEqual([12, 3]);
  });

  it("parses historical ids with rank and exact checkpoint identity", () => {
    expect(
      parseItemIdParts("s4.1f0b9b12-0000-6000-8000-000000000000.27.2"),
    ).toEqual({
      rank: 4,
      checkpointId: "1f0b9b12-0000-6000-8000-000000000000",
      msg: 27,
      block: 2,
    });
    expect(parseItemId("s4.1f0b9b12-0000-6000-8000-000000000000.27.2")).toBeNull();
  });

  it("rejects malformed and non-positive historical ranks", () => {
    expect(parseItemIdParts("_marker.compact_done")).toBeNull();
    expect(parseItemIdParts("s0.cpid.1.0")).toBeNull();
    expect(parseItemIdParts("s2..1.0")).toBeNull();
    expect(parseItemIdParts("s2.cpid.x.0")).toBeNull();
  });
});

describe("sortByItemId", () => {
  it("standard sort: ascending by msg_idx, then by block_idx within the same msg_idx", () => {
    const items: BackendTimelineItem[] = [
      item({ item_id: "2.0", kind: "agent_chat", payload: "third" }),
      item({ item_id: "1.0", kind: "inbound_chat", payload: "first" }),
      item({ item_id: "1.1", kind: "agent_reasoning", payload: "second" }),
    ];
    const sorted = sortByItemId(items);
    expect(sorted.map((i) => i.item_id)).toEqual(["1.0", "1.1", "2.0"]);
  });

  it("ephemeral markers at the end; stable items keep msg_idx order", () => {
    const items: BackendTimelineItem[] = [
      item({ item_id: "_marker.err", kind: "system_marker", payload: "error:x" }),
      item({ item_id: "2.0", kind: "agent_code", payload: "code" }),
      item({ item_id: "_marker.compact", kind: "system_marker", payload: "compact_done" }),
      item({ item_id: "1.0", kind: "inbound_chat", payload: "msg" }),
    ];
    const sorted = sortByItemId(items);
    expect(sorted.map((i) => i.item_id)).toEqual([
      "1.0",
      "2.0",
      "_marker.err",
      "_marker.compact",
    ]);
  });

  it("does not mutate input", () => {
    const items: BackendTimelineItem[] = [
      item({ item_id: "2.0" }),
      item({ item_id: "1.0" }),
    ];
    const copy = [...items];
    sortByItemId(items);
    expect(items).toEqual(copy);
  });

  it("sorts older segment ranks before newer ranks and current items", () => {
    const items: BackendTimelineItem[] = [
      item({ item_id: "2.0" }),
      item({ item_id: "s1.newer-checkpoint.3.0" }),
      item({ item_id: "s2.older-checkpoint.5.1" }),
      item({ item_id: "s2.older-checkpoint.5.0" }),
      item({ item_id: "1.0" }),
      item({ item_id: "s1.newer-checkpoint.1.0" }),
    ];

    expect(sortByItemId(items).map((entry) => entry.item_id)).toEqual([
      "s2.older-checkpoint.5.0",
      "s2.older-checkpoint.5.1",
      "s1.newer-checkpoint.1.0",
      "s1.newer-checkpoint.3.0",
      "1.0",
      "2.0",
    ]);
  });
});
