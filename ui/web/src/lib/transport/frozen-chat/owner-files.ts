import type { WorkspaceDirListing, WorkspaceFileResponse } from "@/lib/contracts/types";

const FILE_LIMIT = 50 * 1024 * 1024;
const CHUNK = 24 * 1024;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
const SHA = /^[0-9a-f]{64}$/;

export type FileRequest = (path: string, signal?: AbortSignal, body?: unknown) => Promise<unknown>;

export interface ChatAttachment {
  readonly id: string;
  readonly name: string;
  readonly size: number;
  readonly content_type: string;
}

export interface OwnerWorkspace {
  list(path: string | undefined, signal: AbortSignal): Promise<WorkspaceDirListing>;
  content(path: string, signal: AbortSignal, sourceItemId?: string, via?: readonly string[]): Promise<WorkspaceFileResponse>;
  file(path: string, signal: AbortSignal, sourceItemId?: string, via?: readonly string[]): Promise<Blob>;
}

export interface OwnerAttachmentUpload {
  stage(file: File, progress: (pct: number) => void, signal: AbortSignal): Promise<{
    file_id: string; name: string; size: number; content_type: string;
  }>;
  discard(id: string): Promise<void>;
}

function object(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

export function isChatAttachment(value: unknown): value is ChatAttachment {
  return object(value) && typeof value.id === "string" && UUID.test(value.id) &&
    typeof value.name === "string" && value.name.length > 0 &&
    typeof value.size === "number" && Number.isSafeInteger(value.size) && value.size > 0 &&
    value.size <= FILE_LIMIT && typeof value.content_type === "string";
}

function hex(bytes: Uint8Array): string {
  return Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
}

async function fileDigest(subtle: Pick<SubtleCrypto, "digest">, data: BufferSource): Promise<string> {
  return hex(new Uint8Array(await subtle.digest("SHA-256", data)));
}

function uploadId(digest: string): string {
  const variant = ((Number.parseInt(digest.charAt(16), 16) & 3) | 8).toString(16);
  return [digest.slice(0, 8), digest.slice(8, 12), `4${digest.slice(13, 16)}`,
    `${variant}${digest.slice(17, 20)}`, digest.slice(20, 32)].join("-");
}

function base64(data: Uint8Array): string {
  let binary = "";
  for (const byte of data) binary += String.fromCharCode(byte);
  return globalThis.btoa(binary);
}

export async function stageOwnerAttachment(request: FileRequest, digest: Pick<SubtleCrypto, "digest">, file: File, progress: (pct: number) => void, signal: AbortSignal) {
  if (file.size === 0 || file.size > FILE_LIMIT) throw new Error("Attachments must be between 1 byte and 50 MiB.");
  const data = new Uint8Array(await file.arrayBuffer());
  signal.throwIfAborted();
  const sha256 = await fileDigest(digest, data);
  const identity = await fileDigest(digest, new TextEncoder().encode(JSON.stringify([file.name, file.size, sha256])));
  const id = uploadId(identity);
  let offset = 0;
  while (offset < data.length) {
    const end = Math.min(offset + CHUNK, data.length);
    const result = await request(`attachments/${id}/parts`, signal, {
      name: file.name, size: file.size, sha256, offset, data: base64(data.subarray(offset, end)),
    });
    if (!object(result) || typeof result.received !== "number" || !Number.isSafeInteger(result.received) ||
        result.received < end || result.received > file.size) throw new Error("Invalid attachment receipt.");
    offset = result.received;
    progress(Math.round(100 * offset / file.size));
  }
  return { file_id: id, name: file.name, size: file.size, content_type: file.type || "application/octet-stream" };
}

function root(value: unknown): value is WorkspaceFileResponse["root"] {
  return object(value) && value.kind === "workspace" && value.path === "" && value.agent_id === null;
}

function date(value: unknown): value is string {
  return typeof value === "string" && Number.isFinite(Date.parse(value));
}

function entry(value: unknown): value is WorkspaceDirListing["entries"][number] {
  if (!object(value) || typeof value.name !== "string" || typeof value.path !== "string" || !date(value.modified_at)) return false;
  return value.kind === "dir" ? value.size === null : value.kind === "file" && typeof value.size === "number";
}

export function readWorkspaceList(value: unknown): WorkspaceDirListing {
  if (!object(value) || !root(value.root) || typeof value.path !== "string" ||
      (value.parent !== null && typeof value.parent !== "string") ||
      typeof value.truncated !== "boolean" || !Array.isArray(value.entries) ||
      !value.entries.every(entry)) throw new Error("Invalid workspace directory.");
  return { root: value.root, path: value.path, parent: value.parent, truncated: value.truncated, entries: value.entries };
}

function referencedFileRoot(value: unknown): value is WorkspaceFileResponse["root"] {
  return object(value) && typeof value.path === "string" &&
    ((value.kind === "machine" || value.kind === "home") && value.agent_id === null ||
      value.kind === "workspace" && (value.agent_id === null ||
        typeof value.agent_id === "number" && Number.isSafeInteger(value.agent_id) && value.agent_id > 0));
}

export function readWorkspaceFile(value: unknown, referenced = false): WorkspaceFileResponse {
  if (!object(value) || !referencedFileRoot(value.root) || (!referenced && !root(value.root)) || typeof value.name !== "string" || typeof value.path !== "string" ||
      typeof value.extension !== "string" || typeof value.content !== "string" || typeof value.binary !== "boolean" ||
      typeof value.size !== "number" || !date(value.modified_at)) throw new Error("Invalid workspace file.");
  return { root: value.root, name: value.name, path: value.path, extension: value.extension, content: value.content,
    binary: value.binary, size: value.size, modified_at: value.modified_at };
}

export async function ownerFileBlob(
  fetchPart: (offset: number, version: string | undefined) => Promise<unknown>,
): Promise<Blob> {
  let offset = 0;
  let version: string | undefined;
  let size: number | undefined;
  let type: string | undefined;
  const slices: Uint8Array<ArrayBuffer>[] = [];
  for (;;) {
    const part = await fetchPart(offset, version);
    if (!object(part) || typeof part.size !== "number" || !Number.isSafeInteger(part.size) ||
        part.size < 0 || part.size > FILE_LIMIT || typeof part.content_type !== "string") throw new Error("Invalid file window.");
    const data = part.content_base64 ?? part.data;
    if (typeof data !== "string" || data.length > 4 * 1024 * 1024) throw new Error("Invalid file data.");
    const bytes = Uint8Array.from(globalThis.atob(data), (value) => value.charCodeAt(0));
    const end = offset + bytes.length;
    const pin = part.version;
    if ((pin !== undefined && (typeof pin !== "string" || !SHA.test(pin))) || (version !== undefined && version !== pin) ||
        (size !== undefined && size !== part.size) || (type !== undefined && type !== part.content_type) ||
        (part.next_offset === null ? end !== part.size : part.next_offset !== end || !bytes.length || end >= part.size)) {
      throw new Error("File changed during transfer.");
    }
    version = pin;
    size = part.size;
    type = part.content_type;
    slices.push(bytes);
    if (part.next_offset === null) return new Blob(slices, { type });
    offset = end;
  }
}
