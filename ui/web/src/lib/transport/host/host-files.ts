import { ATTACHMENT_PART_BYTES } from "@/lib/contracts/constants-generated";
import type { WorkspaceDirListing, WorkspaceFileResponse } from "@/lib/contracts/types";

import { newOperationKey } from "../operation-key";
import { HOST_FILE_LIMIT } from "./wire/inbox-wire";
import {
  validateAttachmentStaged,
  validateAttachmentWindow,
  validateWorkspaceDirListing,
  validateWorkspaceFileResponse,
} from "./wire-validators-generated.cjs";


export type FileRequest = (path: string, signal?: AbortSignal, body?: unknown) => Promise<unknown>;

export interface HtmlPreview {
  readonly url: string;
  /** Empty for workspace paths, absolute directory for outside entries. */
  readonly basePath: string;
}

export interface HostWorkspace {
  preview(path: string, signal: AbortSignal, sourceItemId?: string, via?: readonly string[]): Promise<HtmlPreview>;
  list(path: string | undefined, signal: AbortSignal, sourceItemId?: string, via?: readonly string[]): Promise<WorkspaceDirListing>;
  content(path: string, signal: AbortSignal, sourceItemId?: string, via?: readonly string[]): Promise<WorkspaceFileResponse>;
  /** Address of the file's own bytes, for `src` and download links; the node serves byte ranges. */
  url(path: string, sourceItemId?: string, via?: readonly string[]): string;
}

export interface HostAttachmentUpload {
  stage(file: File, progress: (pct: number) => void, signal: AbortSignal, attachmentId?: string): Promise<{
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
  attachmentId?: string,
) {
  const sizeError = "Attachments must be between 1 byte and 50 MiB.";
  if (file.size > HOST_FILE_LIMIT) throw new Error(sizeError);
  const data = new Uint8Array(await file.arrayBuffer());
  signal.throwIfAborted();
  if (data.length === 0 && file.size > 0) throw new Error("Could not read the file. Try selecting it again.");
  if (data.length === 0 || data.length > HOST_FILE_LIMIT) throw new Error(sizeError);
  if (file.size > 0 && data.length !== file.size) {
    throw new Error("Could not read the full file. Try selecting it again.");
  }
  const size = data.length;
  const sha256 = await fileDigest(digest, data);
  const id = attachmentId ?? newOperationKey();
  let offset = 0;
  while (offset < size) {
    const end = Math.min(offset + ATTACHMENT_PART_BYTES, size);
    const result = await requestPart(id, {
      name: file.name, size, sha256, offset, data: base64(data.subarray(offset, end)),
    }, signal);
    if (!validateAttachmentStaged(result) || result.received < end || result.received > size) {
      throw new Error("Invalid attachment receipt.");
    }
    offset = result.received;
    progress(Math.round(100 * offset / size));
  }
  if (offset !== size) throw new Error("Incomplete attachment upload.");
  return { file_id: id, name: file.name, size, content_type: file.type || "application/octet-stream" };
}

function workspaceRoot(value: WorkspaceFileResponse["root"]): boolean {
  if (value.kind === "workspace") {
    return value.agent_id === null || (typeof value.agent_id === "number" && Number.isSafeInteger(value.agent_id) && value.agent_id > 0);
  }
  return value.agent_id === null;
}

export function readWorkspaceList(value: unknown): WorkspaceDirListing {
  if (!validateWorkspaceDirListing(value) || !workspaceRoot(value.root)) {
    throw new Error("Invalid workspace directory.");
  }
  return value;
}

export function readWorkspaceFile(value: unknown): WorkspaceFileResponse {
  if (!validateWorkspaceFileResponse(value) || !workspaceRoot(value.root)) {
    throw new Error("Invalid workspace file.");
  }
  return value;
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
