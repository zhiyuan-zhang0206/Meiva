import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { expect, it, vi } from "vitest";

import { noAgentList } from "./agent-list";
import { attachmentFileBlob, readWorkspaceFile, readWorkspaceList, stageHostAttachment } from "../host-files";
import { createLiveChatClient, isChatQuote, readLiveCommands } from "../live";
import { readLiveQuestions, readQuestionsChanged } from "../wire/live-question-wire";
import { readLiveChatStream } from "../live-stream";
import { applyListFrame, checkLiveSubmission, readListEvent, readLiveCancellation, readTimelinePageV4, readLiveWorkspaceDocument } from "../live-wire";
import { readNodeBalances, readNodeUsage } from "../status";
import { checkChatViewReceipt } from "../wire/view-wire";
import { validateForkResult, validateForkSubmission, validateHostSchedulesSnapshot } from "../wire-validators-generated.cjs";

interface Example { valid: unknown; invalid: unknown }
const examples = JSON.parse(readFileSync(
  resolve(process.cwd(), "../../base/api_contracts/tests/fixtures/web_wire_cases.json"), "utf8",
)) as Record<string, Example>;

const signal = new AbortController().signal;
function readRows(value: unknown) {
  const frame = readListEvent({
    type: "roster", reset: true, removed: [], pending_hosts: [], hosts: {}, ...(value as object),
  });
  if (frame.type !== "roster") throw new Error("Not a roster frame.");
  return applyListFrame(null, frame).agents;
}

const [agent] = readRows(examples.roster.valid);

const reads = {
  roster: readRows,
  timeline: (value: unknown) => readTimelinePageV4(value).items,
  open_questions_feed: readLiveQuestions,
  questions_changed: readQuestionsChanged,
  commands: readLiveCommands,
  send_receipt: (value: unknown) => checkLiveSubmission(value, agent, "op-1"),
  attached_send_receipt: (value: unknown) => checkLiveSubmission(value, agent, "op-2"),
  cancel_turn_receipt: (value: unknown) => readLiveCancellation(value, agent, "turn-1"),
  compact_queued_receipt: (value: unknown) => checkLiveSubmission(value, agent, "op-3"),
  chat_view_receipt: (value: unknown) => checkChatViewReceipt(value, agent),
  usage: (value: unknown) => readNodeUsage(value, 0),
  balances: readNodeBalances,
  schedules: (value: unknown) => {
    if (!validateHostSchedulesSnapshot(value)) throw new Error("Invalid HostSchedulesSnapshot.");
    return value;
  },
  workspace_document: readLiveWorkspaceDocument,
  workspace_listing: readWorkspaceList,
  workspace_file: readWorkspaceFile,
};

it.each(Object.entries(reads))("reads %s through the transport and rejects malformed data", (family, read) => {
  const { valid, invalid } = examples[family];
  expect(read(valid)).toBeDefined();
  expect(() => read(invalid)).toThrow();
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
    `event: item_upsert\ndata: ${JSON.stringify(data)}\n\n`,
    { headers: { "Content-Type": "text/event-stream" } },
  );
  const emit = vi.fn();
  const { valid, invalid } = examples.stream;
  await readLiveChatStream(frame(valid), emit);
  expect(emit).toHaveBeenCalledExactlyOnceWith(valid);
  await expect(readLiveChatStream(frame(invalid), emit)).rejects.toThrow();
});

it("assembles attachment_window through the file reader", async () => {
  const assemble = attachmentFileBlob;
  const { valid, invalid } = examples.attachment_window;
  await expect(assemble(() => Promise.resolve(valid))).resolves.toMatchObject({ size: 1, type: "text/plain" });
  await expect(assemble(() => Promise.resolve(invalid))).rejects.toThrow();
});

it("reads activity and attachment-discard replies through the scoped client", async () => {
  const session = { roster: { agents: [agent], unavailableHosts: [], pendingHosts: [], hosts: {}, carried: new Set<never>() } };
  const request = vi.fn<() => Promise<unknown>>();
  const client = createLiveChatClient(() => session, request, () => Promise.resolve(), noAgentList);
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

it.each([
  ["empty", 0, "Could not read the file. Try selecting it again."],
  ["truncated", 1, "Could not read the full file. Try selecting it again."],
  ["longer", 3, "Could not read the full file. Try selecting it again."],
] as const)("rejects a nonempty file with a %s buffer read before posting", async (_case, readSize, message) => {
  class MisreadFile extends File {
    override arrayBuffer() { return Promise.resolve(new ArrayBuffer(readSize)); }
  }
  const request = vi.fn();
  const file = new MisreadFile(["ab"], "notes.txt");
  await expect(stageHostAttachment(request, crypto.subtle, file, vi.fn(), signal)).rejects.toThrow(message);
  expect(request).not.toHaveBeenCalled();
});

it("rejects a receipt that has fewer bytes than the final part", async () => {
  const file = new File(["ab"], "notes.txt");
  const progress = vi.fn();
  await expect(stageHostAttachment(
    () => Promise.resolve({ received: 1 }), crypto.subtle, file, progress, signal,
  )).rejects.toThrow("Invalid attachment receipt.");
  expect(progress).not.toHaveBeenCalled();
});

it("uses the supplied attachment ID and generates distinct UUIDv4s for standalone uploads", async () => {
  const file = new File(["ab"], "notes.txt");
  const explicit = "0190a000-0000-4000-9000-00000000f019";
  const request = vi.fn<(id: string, body: unknown, signal: AbortSignal) => Promise<unknown>>()
    .mockResolvedValue({ received: 2 });
  const stage = (id?: string) => stageHostAttachment(request, crypto.subtle, file, vi.fn(), signal, id);
  const supplied = await stage(explicit);
  const first = await stage();
  const second = await stage();
  const uuid4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
  expect(supplied.file_id).toBe(explicit);
  expect(first.file_id).toMatch(uuid4);
  expect(second.file_id).toMatch(uuid4);
  expect(new Set([supplied.file_id, first.file_id, second.file_id]).size).toBe(3);
  expect(request.mock.calls.map(([id]) => id)).toEqual([explicit, first.file_id, second.file_id]);
  for (const [, body] of request.mock.calls) {
    expect(body).toMatchObject({ name: "notes.txt", size: 2, offset: 0, data: "YWI=" });
  }
});

it("validates file and message quotes through isChatQuote", () => {
  const id = "0190a000-0000-7000-8000-000000000305";
  expect(isChatQuote({
    source_agent_id: id, source_role: "assistant", source_item_id: "pub:1",
    author: "Agent", created_at: "", text: "legacy reply",
  })).toBe(true);
  expect(isChatQuote({
    source_agent_id: id, source_role: "assistant", author: "Agent", text: "streamed excerpt",
  })).toBe(true);
  expect(isChatQuote({ kind: "file", source_agent_id: id, path: "to_user.md", text: "status" })).toBe(true);
  expect(isChatQuote({
    kind: "file", source_agent_id: id, path: "src/app.py", text: "```python\nx = 1\n```",
    line_range: "L10-L12", source_item_id: "pub:1", via: ["docs/index.md"],
  })).toBe(true);
  for (const bad of [
    { kind: "file", source_agent_id: id, path: "", text: "x" },
    { kind: "file", source_agent_id: id, path: "a\nb", text: "x" },
    { kind: "file", source_agent_id: id, path: "a.py", text: "   " },
    { kind: "file", source_agent_id: id, path: "a.py", text: "x", line_range: "L12-L10" },
    { kind: "file", source_agent_id: id, path: "a.py", text: "x", line_range: "10-12" },
    { kind: "file", source_agent_id: id, path: "a.py", text: "x", via: [] },
    { kind: "file", source_agent_id: id, path: "a.py", text: "x", extra: true },
    { kind: "other", source_agent_id: id, path: "a.py", text: "x" },
  ]) {
    expect(isChatQuote(bad)).toBe(false);
  }
});

it("validates ForkSubmission and ForkResult wire contracts", () => {
  const src = "0190a000-0000-7000-8000-000000000101";
  const child = "0190a000-0000-7000-8000-000000000102";
  expect(validateForkSubmission({ label: "", prompt: "branch B" })).toBe(true);
  expect(validateForkSubmission({ label: "ok", extra: true })).toBe(false);
  const base = {
    agent: child,
    alias: null,
    node: "air",
    harness: "codex",
    model: "gpt-6.2-sol",
    fork_source_agent: src,
  };
  expect(validateForkResult({ ...base, status: "forked" })).toBe(true);
  expect(validateForkResult({ ...base, status: "scheduled" })).toBe(true);
  expect(validateForkResult({ ...base, status: "pending" })).toBe(false);
  expect(validateForkResult(base)).toBe(false);
});

it("rejects non-positive entries in timeline markdown_image_dimensions", () => {
  const validPage = examples.timeline.valid as {
    items: Record<string, unknown>[];
    [key: string]: unknown;
  };
  const baseItem = validPage.items[0];
  const baseMeta = (baseItem.meta as Record<string, unknown> | undefined) ?? {};
  const withDims = (dims: unknown) => ({
    ...validPage,
    items: [{ ...baseItem, meta: { ...baseMeta, markdown_image_dimensions: dims } }],
  });
  expect(
    readTimelinePageV4(withDims({ "./a.png": { width: 320, height: 240 } })).items[0].meta
      ?.markdown_image_dimensions,
  ).toEqual({ "./a.png": { width: 320, height: 240 } });
  expect(() => readTimelinePageV4(withDims({ "./a.png": { width: 0, height: 10 } }))).toThrow();
  expect(() => readTimelinePageV4(withDims({ "./a.png": { width: 10, height: -1 } }))).toThrow();
});
