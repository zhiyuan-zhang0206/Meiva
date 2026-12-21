// Timeline reducer unit tests — pure function, no jsdom / RTL.

import { describe, expect, it } from "vitest";

import {
  parseItemIdParts,
  standingHeadNoteIds,
} from "./timeline";
import type { BackendTimelineItem } from "../contracts/types";

let _id_counter_fix = 0;
function item(overrides: Partial<BackendTimelineItem>): BackendTimelineItem {
  return {
    item_id: `fix.${++_id_counter_fix}`,
    kind: "assistant_message",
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
      item({ item_id: "0.0", kind: "system_note", note_type: "platform_notice" }),
      item({ item_id: "1.0", kind: "system_note", source: "exec_timeout" }),
      item({ item_id: "2.0", kind: "system_note", source: "timezone" }),
      item({ item_id: "3.0", kind: "system_note", source: "memory" }),
      item({ item_id: "4.0", kind: "system_note", source: "agent_id" }),
      item({ item_id: "5.0", kind: "system_note", source: "agent_memory" }),
      item({ item_id: "6.0", kind: "system_note", note_type: "compact_summary", note_harness: "meiva" }),
    ];
    expect(standingHeadNoteIds(items)).toEqual(new Set(["1.0", "2.0", "3.0", "4.0", "5.0"]));
  });

  it("stops the run at the first non-marker (compact summary / real item)", () => {
    const items = [
      item({ item_id: "0.0", kind: "system_note", note_type: "platform_notice" }),
      item({ item_id: "1.0", kind: "system_note", source: "exec_timeout" }),
      item({ item_id: "2.0", kind: "system_note", note_type: "compact_summary", note_harness: "meiva" }),
      // Mid-conversation markers are NOT head notes — they sit after real items.
      item({ item_id: "3.0", kind: "user_message" }),
      item({ item_id: "4.0", kind: "system_note", source: "memory" }),
    ];
    expect(standingHeadNoteIds(items)).toEqual(new Set(["1.0"]));
  });

  it("stops the run at an untagged marker (source=null catch-all rows are not head notes)", () => {
    // Pre-tag checkpoint rows / retired markers render as system_marker with
    // source=null via the catch-all. They are stale rows, not standing head
    // notes, and must end the run — otherwise old data would be re-attached
    // to every window and skipped in paging.
    const items = [
      item({ item_id: "0.0", kind: "system_note", note_type: "platform_notice" }),
      item({ item_id: "1.0", kind: "system_note", source: "exec_timeout" }),
      item({ item_id: "2.0", kind: "system_note", source: null, payload: "legacy" }),
      item({ item_id: "3.0", kind: "system_note", source: "memory" }),
    ];
    expect(standingHeadNoteIds(items)).toEqual(new Set(["1.0"]));
  });

  it("returns an empty set when there is no 0.0 prompt", () => {
    expect(
      standingHeadNoteIds([item({ item_id: "1.0", kind: "system_note", source: "memory" })]),
    ).toEqual(new Set());
  });

  it("returns an empty set for an empty list", () => {
    expect(standingHeadNoteIds([])).toEqual(new Set());
  });

  it("does not treat historical segment head notes as current head notes", () => {
    const items = [
      item({ item_id: "s2.cpid2.0.0", kind: "system_note", note_type: "platform_notice" }),
      item({ item_id: "s2.cpid2.1.0", kind: "system_note", source: "exec_timeout" }),
      item({ item_id: "0.0", kind: "system_note", note_type: "platform_notice" }),
      item({ item_id: "1.0", kind: "system_note", source: "exec_timeout" }),
      item({ item_id: "2.0", kind: "system_note", source: "memory" }),
      item({ item_id: "6.0", kind: "system_note", note_type: "compact_summary", note_harness: "meiva" }),
    ];
    expect(standingHeadNoteIds(items)).toEqual(new Set(["1.0", "2.0"]));
  });

  it("returns external harness contiguous system_marker run right after h0.0", () => {
    const items = [
      item({ item_id: "h0.0", kind: "system_note", note_type: "platform_notice" }),
      item({ item_id: "h1.0", kind: "system_note", source: "exec_timeout" }),
      item({ item_id: "h2.0", kind: "system_note", source: "timezone" }),
      item({ item_id: "h3.0", kind: "system_note", source: "memory" }),
      item({ item_id: "h4.0", kind: "system_note", source: "agent_id" }),
      item({ item_id: "h5.0", kind: "system_note", source: "agent_memory" }),
      item({ item_id: "h1161.0", kind: "assistant_message" }),
    ];
    expect(standingHeadNoteIds(items)).toEqual(
      new Set(["h1.0", "h2.0", "h3.0", "h4.0", "h5.0"]),
    );
  });

  it("stops the run at lifecycle_* or unknown system_marker sources", () => {
    const items = [
      item({ item_id: "0.0", kind: "system_note", note_type: "platform_notice" }),
      item({ item_id: "1.0", kind: "system_note", source: "exec_timeout" }),
      item({ item_id: "2.0", kind: "system_note", source: "lifecycle_resurrect" }),
      item({ item_id: "3.0", kind: "system_note", source: "lifecycle_restart" }),
      item({ item_id: "4.0", kind: "system_note", source: "impersonation" }),
      item({ item_id: "5.0", kind: "system_note", source: "memory" }),
    ];
    expect(standingHeadNoteIds(items)).toEqual(new Set(["1.0"]));
  });
});

describe("parseItemIdParts", () => {
  it("parses current ids", () => {
    expect(parseItemIdParts("12.3")).toEqual({
      rank: 0,
      checkpointId: null,
      msg: 12,
      block: 3,
    });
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
  });

  it("rejects malformed and non-positive historical ranks", () => {
    expect(parseItemIdParts("_marker.compact_done")).toBeNull();
    expect(parseItemIdParts("s0.cpid.1.0")).toBeNull();
    expect(parseItemIdParts("s2..1.0")).toBeNull();
    expect(parseItemIdParts("s2.cpid.x.0")).toBeNull();
  });
});
