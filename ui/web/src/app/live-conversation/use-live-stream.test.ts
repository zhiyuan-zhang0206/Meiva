import { expect, it } from "vitest";

import { draftTimelineItems, foldLiveDraft } from "./use-live-stream";

it("keeps contiguous drafts through timeline updates and clears them on reset", () => {
  const first = { kind: "runtime_draft", inbox_id: "12", block: 0, index: 0, text: "one " } as const;
  const second = { ...first, index: 1, text: "two" };
  const open = foldLiveDraft(new Map(), first);
  expect(draftTimelineItems(open, "11")).toEqual([]);
  expect(draftTimelineItems(open, "12")[0]).toMatchObject({ payload: "one ", partial: true });
  const workUpdated = foldLiveDraft(open, { kind: "timeline_head" });
  expect(workUpdated).toBe(open);
  const joined = foldLiveDraft(workUpdated, second);
  expect(draftTimelineItems(joined, "12").map((item) => item.payload)).toEqual(["one two"]);
  expect(foldLiveDraft(joined, { ...first, index: 4 }).size).toBe(0);
  expect(foldLiveDraft(new Map(), second).size).toBe(0);
  expect(foldLiveDraft(joined, { kind: "reset" }).size).toBe(0);
  expect(draftTimelineItems(joined, undefined)).toEqual([]);
});
