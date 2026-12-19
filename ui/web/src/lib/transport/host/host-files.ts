import type { WorkspaceDirListing, WorkspaceFileResponse } from "@/lib/contracts/types";

import { HOST_FILE_LIMIT } from "./inbox-wire";
import {
  validateAttachmentStaged,
  validateAttachmentWindow,
  validateWorkspaceDirListing,
  validateWorkspaceFileChunk,
  validateWorkspaceFileResponse,
} from "./wire-validators-generated.cjs";

const CHUNK = 24 * 1024;

export type FileRequest = (path: string, signal?: AbortSignal, body?: unknown) => Promise<unknown>;

export interface HostWorkspace {
  list(path: string | undefined, signal: AbortSignal): Promise<WorkspaceDirListing>;
  content(path: string, signal: AbortSignal, sourceItemId?: string, via?: readonly string[]): Promise<WorkspaceFileResponse>;
  file(path: string, signal: AbortSignal, sourceItemId?: string, via?: readonly string[]): Promise<Blob>;
}

export interface HostAttachmentUpload {
  stage(file: File, progress: (pct: number) => void, signal: AbortSignal): Promise<{
    file_id: string; name: string; size: number; content_type: string;
  }>;
  discard(id: string): Promise<void>;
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

export async function stageHostAttachment(
  requestPart: (attachmentId: string, body: unknown, signal: AbortSignal) => Promise<unknown>,
  digest: Pick<SubtleCrypto, "digest">,
  file: File,
  progress: (pct: number) => void,
  signal: AbortSignal,
) {
  if (file.size === 0 || file.size > HOST_FILE_LIMIT) throw new Error("Attachments must be between 1 byte and 50 MiB.");
  const data = new Uint8Array(await file.arrayBuffer());
  signal.throwIfAborted();
  const sha256 = await fileDigest(digest, data);
  const identity = await fileDigest(digest, new TextEncoder().encode(JSON.stringify([file.name, file.size, sha256])));
  const id = uploadId(identity);
  let offset = 0;
  while (offset < data.length) {
    const end = Math.min(offset + CHUNK, data.length);
    const result = await requestPart(id, {
      name: file.name, size: file.size, sha256, offset, data: base64(data.subarray(offset, end)),
    }, signal);
    if (!validateAttachmentStaged(result) || result.received < end || result.received > file.size) {
      throw new Error("Invalid attachment receipt.");
    }
    offset = result.received;
    progress(Math.round(100 * offset / file.size));
  }
  return { file_id: id, name: file.name, size: file.size, content_type: file.type || "application/octet-stream" };
}

function workspaceRoot(value: WorkspaceFileResponse["root"], referenced: boolean): boolean {
  if (value.kind === "workspace") {
    return referenced
      ? value.agent_id === null || (typeof value.agent_id === "number" && Number.isSafeInteger(value.agent_id) && value.agent_id > 0)
      : value.path === "" && value.agent_id === null;
  }
  return referenced && value.agent_id === null;
}

export function readWorkspaceList(value: unknown): WorkspaceDirListing {
  if (!validateWorkspaceDirListing(value) ||
      value.root.kind !== "workspace" || value.root.path !== "" || value.root.agent_id !== null) {
    throw new Error("Invalid workspace directory.");
  }
  return value;
}

export function readWorkspaceFile(value: unknown, referenced = false): WorkspaceFileResponse {
  if (!validateWorkspaceFileResponse(value) || !workspaceRoot(value.root, referenced)) {
    throw new Error("Invalid workspace file.");
  }
  return value;
}

export async function workspaceFileBlob(
  fetchPart: (offset: number, version: string | undefined) => Promise<unknown>,
): Promise<Blob> {
  let offset = 0;
  let version: string | undefined;
  let size: number | undefined;
  let type: string | undefined;
  const slices: Uint8Array<ArrayBuffer>[] = [];
  for (;;) {
    const part = await fetchPart(offset, version);
    if (!validateWorkspaceFileChunk(part) || part.size < 0 || part.size > HOST_FILE_LIMIT ||
        part.content_base64.length > 4 * 1024 * 1024) throw new Error("Invalid file window.");
    const bytes = Uint8Array.from(globalThis.atob(part.content_base64), (value) => value.charCodeAt(0));
    const end = offset + bytes.length;
    if ((version !== undefined && version !== part.version) ||
        (size !== undefined && size !== part.size) || (type !== undefined && type !== part.content_type) ||
        (part.next_offset === null ? end !== part.size : part.next_offset !== end || !bytes.length || end >= part.size)) {
      throw new Error("File changed during transfer.");
    }
    version = part.version;
    size = part.size;
    type = part.content_type;
    slices.push(bytes);
    if (part.next_offset === null) return new Blob(slices, { type });
    offset = end;
  }
}

export async function attachmentFileBlob(
  fetchPart: (offset: number) => Promise<unknown>,
): Promise<Blob> {
  let offset = 0;
  let size: number | undefined;
  let type: string | undefined;
  const slices: Uint8Array<ArrayBuffer>[] = [];
  for (;;) {
    const part = await fetchPart(offset);
    if (!validateAttachmentWindow(part) || part.size < 0 || part.size > HOST_FILE_LIMIT ||
        part.data.length > 4 * 1024 * 1024) throw new Error("Invalid file window.");
    const bytes = Uint8Array.from(globalThis.atob(part.data), (value) => value.charCodeAt(0));
    const end = offset + bytes.length;
    if ((size !== undefined && size !== part.size) || (type !== undefined && type !== part.content_type) ||
        (part.next_offset === null ? end !== part.size : part.next_offset !== end || !bytes.length || end >= part.size)) {
      throw new Error("File changed during transfer.");
    }
    size = part.size;
    type = part.content_type;
    slices.push(bytes);
    if (part.next_offset === null) return new Blob(slices, { type });
    offset = end;
  }
}
