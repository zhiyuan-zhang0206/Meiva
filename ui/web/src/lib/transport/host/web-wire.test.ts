import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { expect, it, vi } from "vitest";

import { attachmentFileBlob, readWorkspaceFile, readWorkspaceList, stageHostAttachment, workspaceFileBlob } from "./host-files";
import { createLiveChatClient, readLiveCommands } from "./live";
import { readLiveQuestions, readQuestionsChanged } from "./live-question-wire";
import { readLiveChatStream } from "./live-stream";
import { checkLiveSubmission, readLiveCancellation, readLiveRosterResult, readLiveTimeline, readLiveWorkspaceDocument } from "./live-wire";
import { readNodeSchedulesSnapshot } from "./schedules";
import { readNodeBalances, readNodeStatus, readNodeUsage } from "./status";
import { checkChatViewReceipt } from "./view-wire";

interface Example { valid: unknown; invalid: unknown }
const examples = JSON.parse(readFileSync(
  resolve(process.cwd(), "../../base/api_contracts/tests/fixtures/web_wire_cases.json"), "utf8",
)) as Record<string, Example>;

const unexpected = (error: string): never => { throw new Error(error); };
const signal = new AbortController().signal;
const [agent] = readLiveRosterResult(examples.roster.valid, unexpected).agents;

const reads = {
  roster: (value: unknown) => readLiveRosterResult(value, unexpected).agents,
  timeline: (value: unknown) => readLiveTimeline(value, null, unexpected).entries,
  open_questions_feed: readLiveQuestions,
  questions_changed: readQuestionsChanged,
  commands: readLiveCommands,
  send_receipt: (value: unknown) => checkLiveSubmission(value, agent, "op-1"),
  attached_send_receipt: (value: unknown) => checkLiveSubmission(value, agent, "op-2"),
  cancel_turn_receipt: (value: unknown) => readLiveCancellation(value, agent, "turn-1"),
  compact_queued_receipt: (value: unknown) => checkLiveSubmission(value, agent, "op-3"),
  chat_view_receipt: (value: unknown) => checkChatViewReceipt(value, agent),
  status: readNodeStatus,
  usage: (value: unknown) => readNodeUsage(value, 0),
  balances: readNodeBalances,
  schedules: readNodeSchedulesSnapshot,
  workspace_document: readLiveWorkspaceDocument,
  workspace_listing: readWorkspaceList,
  workspace_file: readWorkspaceFile,
};

it.each(Object.entries(reads))("reads %s through the transport and rejects malformed data", (family, read) => {
  const { valid, invalid } = examples[family];
  expect(read(valid)).toBeDefined();
  expect(() => read(invalid)).toThrow();
});

it("preserves the roster and timeline rows and rejects a bare command array", () => {
  expect(reads.roster(examples.roster.valid)).toEqual([agent]);
  expect(reads.timeline(examples.timeline.valid)).toMatchObject([{ inbox_id: 1 }]);
  expect(readLiveCommands(examples.commands.valid)).toMatchObject([{ name: "ship" }]);
  expect(() => readLiveCommands([])).toThrow("Invalid command catalog.");
});

it("validates each attachment in the submitted message receipt", () => {
  const { valid, invalid } = examples.attachment_info;
  const receipt = examples.attached_send_receipt.valid as object;
  const withAttachment = (attachment: unknown) => ({
    ...receipt, attachment_payload: JSON.stringify({ attachments: [attachment] }),
  });
  expect(reads.attached_send_receipt(withAttachment(valid)).attachments).toEqual([valid]);
  expect(() => reads.attached_send_receipt(withAttachment(invalid))).toThrow();
});

it("reads the stream event through the SSE reader", async () => {
  const frame = (data: unknown) => new Response(
    `event: runtime_draft\ndata: ${JSON.stringify(data)}\n\n`,
    { headers: { "Content-Type": "text/event-stream" } },
  );
  const emit = vi.fn();
  const { valid, invalid } = examples.stream;
  await readLiveChatStream(frame(valid), emit);
  expect(emit).toHaveBeenCalledExactlyOnceWith(valid);
  await expect(readLiveChatStream(frame(invalid), emit)).rejects.toThrow();
});

it.each([
  ["workspace_chunk", workspaceFileBlob],
  ["attachment_window", attachmentFileBlob],
] as const)("assembles %s through the file reader", async (family, assemble) => {
  const { valid, invalid } = examples[family];
  await expect(assemble(() => Promise.resolve(valid))).resolves.toMatchObject({ size: 1, type: "text/plain" });
  await expect(assemble(() => Promise.resolve(invalid))).rejects.toThrow();
});

it("reads activity and attachment-discard replies through the scoped client", async () => {
  const session = { liveAgents: new Map([[agent.agent, agent]]) };
  const request = vi.fn<() => Promise<unknown>>();
  const client = createLiveChatClient(() => session, request, () => Promise.resolve());
  const activity = examples.activity;
  request.mockResolvedValueOnce(activity.valid).mockResolvedValueOnce(activity.invalid);
  await expect(client.activity(agent, null, signal)).resolves.toEqual(activity.valid);
  await expect(client.activity(agent, null, signal)).rejects.toThrow();
  const discarded = examples.attachment_discarded;
  request.mockResolvedValueOnce(discarded.valid).mockResolvedValueOnce(discarded.invalid);
  const uploads = client.attachmentUploads(agent, crypto.subtle);
  await expect(uploads.discard("00000000-0000-4000-9000-00000000f019")).resolves.toBeUndefined();
  await expect(uploads.discard("00000000-0000-4000-9000-00000000f019")).rejects.toThrow();
});

it("reads the attachment staging receipt through the uploader", async () => {
  const { valid, invalid } = examples.attachment_staged;
  const file = new File(["a"], "a.txt", { type: "text/plain" });
  const stage = (reply: unknown) => stageHostAttachment(
    () => Promise.resolve(reply), crypto.subtle, file, vi.fn(), signal,
  );
  await expect(stage(valid)).resolves.toMatchObject({ size: 1, name: "a.txt" });
  await expect(stage(invalid)).rejects.toThrow();
});
