import { expect, it } from "vitest";
import type { BackendTimelineItem, UserMessage } from "../contracts/types";
import { withUserMessages } from "./use-user-messages";

const publication: UserMessage = {
  id: 1, agent_id: 7, mode: "prefix", source_key: "assistant:message-1:0.0",
  content: "Ready", suggestions: [],
  created_at: "2026-11-06T00:00:00Z", seen: false,
};

function nativeReply(
  id: string, text: string, messageId: string, userFacing = true,
): BackendTimelineItem {
  return {
    item_id: id, kind: "agent_chat", payload: text, source: null,
    source_message_id: messageId, created_at: null, inbound_id: null,
    user_facing: userFacing, show_timestamp: true,
  };
}

it.each(["naive", "prefix", "sdk"] as const)("keeps %s routing when attaching a durable publication", (mode) => {
  const streamed = [nativeReply("3.0", "Ready", "message-1", mode !== "sdk")];
  const records = mode === "sdk" ? [{ ...publication, mode, source_key: "sdk:publication-1" }] : [{ ...publication, mode }];
  const merged = withUserMessages(streamed, records);
  expect(merged.filter((item) => item.user_facing)).toHaveLength(1);
  expect(merged.find((item) => item.userDelivery)?.userDelivery?.id).toBe(1);
});

it("recovers SDK publications independently of compacted conversation history", () => {
  const merged = withUserMessages([], [{ ...publication, mode: "sdk", source_key: "sdk:publication-1" }]);
  expect(merged).toHaveLength(1);
  expect(merged[0].payload).toBe("Ready");
});

it.each(["naive", "prefix"] as const)("keeps %s history pagination owned by the timeline", (mode) => {
  const record = { ...publication, mode };
  const recent = [nativeReply("9.0", "Latest", "message-2")];
  expect(withUserMessages(recent, [record]).map((item) => item.item_id)).toEqual(["9.0"]);
  const older = [nativeReply("2.0", "Ready", "message-1")];
  const loaded = withUserMessages([...older, ...recent], [record]);
  expect(loaded.map((item) => item.item_id)).toEqual(["2.0", "9.0"]);
  expect(loaded[0].userDelivery).toEqual(record);
});

it("uses persisted source identity after message indexes change through compaction", () => {
  const streamed = [nativeReply("2.0", "Ready", "message-1")];
  expect(withUserMessages(streamed, [publication])).toHaveLength(1);
});

// meiva:note
// An external harness item names its delivery record by `publication_key`, the key the backend
// published the reply under (harness:claude:<uuid>, harness:codex:<id>); its item id is a record
// offset that the key does not contain.
// meiva:link ui/web/src/docs/frontend-components/agent-sidebar.md
const harnessItem = (itemId: string, payload: string, publicationKey?: string): BackendTimelineItem => ({
  item_id: itemId, kind: "agent_chat", source: null, payload, created_at: "2026-11-10T00:00:00Z",
  inbound_id: null, user_facing: true, show_timestamp: true, publication_key: publicationKey,
});

it("attaches an external harness record to the item that carries its publication key", () => {
  const record: UserMessage = { ...publication, id: 4, source_key: "harness:claude:uuid-5", content: "From the harness" };
  const merged = withUserMessages(
    [harnessItem("h3.0", "other", "harness:claude:uuid-3"), harnessItem("h5.0", "From the harness", "harness:claude:uuid-5")],
    [record],
  );
  expect(merged.map((item) => item.userDelivery?.id)).toEqual([undefined, 4]);
});

it("does not attach a harness record to an item with another key, and renders no row for it", () => {
  const record: UserMessage = { ...publication, id: 4, source_key: "harness:codex:item-5", content: "Lost", mode: "prefix" };
  const merged = withUserMessages([harnessItem("h6.0", "Lost", "harness:codex:item-6"), harnessItem("h7.0", "No key")], [record]);
  expect(merged).toHaveLength(2);
  expect(merged.map((item) => item.userDelivery)).toEqual([undefined, undefined]);
});

it("does not read an offset-shaped key as a delivery record", () => {
  const record: UserMessage = { ...publication, id: 4, source_key: "harness:h5.0", content: "Old key" };
  expect(withUserMessages([harnessItem("h5.0", "Old key")], [record])[0].userDelivery).toBeUndefined();
});

it("keeps harness and native records on their own items in a merged cross-harness timeline", () => {
  const native: BackendTimelineItem = { ...harnessItem("0.1", "native"), source_message_id: "message-1" };
  const nativeRecord: UserMessage = { ...publication, id: 1, source_key: "assistant:message-1:0.1" };
  const harnessRecord: UserMessage = { ...publication, id: 2, source_key: "harness:claude:uuid-9", content: "harness" };
  const merged = withUserMessages([native, harnessItem("h9.0", "harness", "harness:claude:uuid-9")], [nativeRecord, harnessRecord]);
  expect(merged.map((item) => item.userDelivery?.id)).toEqual([1, 2]);
});

it("never attaches a delivery to an overlay row of an external harness", () => {
  const live = [nativeReply("live.t1.msg_a:0", "writing", "draft-1")];
  const message: UserMessage = { ...publication, mode: "prefix", source_key: "harness:live.t1.msg_a:0" };
  expect(withUserMessages(live, [message])[0].userDelivery).toBeUndefined();
});
