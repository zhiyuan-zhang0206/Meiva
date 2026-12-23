"use client";

import { create } from "zustand";

import type { BrowserObjectUrls } from "../browser/browser";
import { errMsg } from "../contracts/errors";
import type { AgentUuid } from "../contracts/types";
import { isRasterImageType } from "../format/utils";
import type { HostAttachmentUpload } from "../transport/host/live";
import { newOperationKey } from "../transport/operation-key";

// meiva:note
// Attachments belong to a conversation, not to the composer that shows them: each file uploads as
// soon as it is chosen and keeps uploading while the composer is unmounted. An entry leaves when
// it is sent, removed, its Agent is gone, or the session ends.
// meiva:link ui/web/src/docs/frontend-components/frontend-components.md
export interface StagedAttachment {
  readonly key: string;
  readonly file: File;
  readonly name: string;
  readonly size: number;
  readonly contentType: string;
  readonly previewUrl: string | null;
  readonly status: "uploading" | "ready" | "error";
  readonly progress: number;
  readonly fileId: string | null;
  readonly error: string | null;
}

export interface StagedEntry extends StagedAttachment {
  /** The current upload attempt; a settled attempt that no longer matches is ignored. */
  readonly attempt: AbortController;
  readonly revokePreview: () => void;
}

export interface StagedUploads {
  readonly byAgent: Readonly<Record<string, readonly StagedEntry[] | undefined>>;
  stage: (agent: AgentUuid, files: readonly File[], port: HostAttachmentUpload, objectUrls: BrowserObjectUrls) => void;
  retry: (agent: AgentUuid, key: string, port: HostAttachmentUpload) => void;
  remove: (agent: AgentUuid, key: string, port: HostAttachmentUpload | undefined) => void;
  /** Takes entries out of the composer for a send, keeping their previews alive. */
  take: (agent: AgentUuid, keys: readonly string[]) => readonly StagedEntry[];
  /** Returns the entries of a failed send ahead of those staged since. */
  putBack: (agent: AgentUuid, entries: readonly StagedEntry[]) => void;
  /** Forget entries the host already consumed or can no longer take. */
  drop: (agent: AgentUuid, keys: readonly string[]) => void;
  release: (agent: AgentUuid) => void;
  clear: () => void;
}

export const hasStagedUploads = (state: StagedUploads): boolean =>
  Object.values(state.byAgent).some((entries) => entries !== undefined && entries.length > 0);

function dispose(entry: StagedEntry): void {
  entry.attempt.abort();
  entry.revokePreview();
}

export const useStagedUploads = create<StagedUploads>()((set, get) => {
  const entriesOf = (agent: AgentUuid) => get().byAgent[agent] ?? [];
  const write = (agent: AgentUuid, entries: readonly StagedEntry[]) =>
    set((s) => ({ byAgent: { ...s.byAgent, [agent]: entries } }));

  // False when the attempt was superseded: its entry is gone or was restarted.
  function settle(agent: AgentUuid, attempt: AbortController, patch: Partial<StagedEntry>): boolean {
    const entries = entriesOf(agent);
    if (!entries.some((entry) => entry.attempt === attempt)) return false;
    write(agent, entries.map((entry) => entry.attempt === attempt ? { ...entry, ...patch } : entry));
    return true;
  }

  function upload(agent: AgentUuid, entry: StagedEntry, port: HostAttachmentUpload): void {
    const { attempt, file } = entry;
    port.stage(file, (progress) => { settle(agent, attempt, { progress }); }, attempt.signal).then(
      (staged) => {
        const kept = settle(agent, attempt, {
          status: "ready",
          progress: 100,
          fileId: staged.file_id,
          name: staged.name,
          size: staged.size,
          contentType: staged.content_type,
          error: null,
        });
        if (!kept) void port.discard(staged.file_id).catch(() => undefined);
      },
      (error: unknown) => { settle(agent, attempt, { status: "error", error: errMsg(error) }); },
    );
  }

  return {
    byAgent: {},
    stage: (agent, files, port, objectUrls) => {
      for (const file of files) {
        const previewUrl = isRasterImageType(file.type) ? objectUrls.create(file) : null;
        const entry: StagedEntry = {
          key: previewUrl ?? `att-${newOperationKey()}`,
          file,
          name: file.name,
          size: file.size,
          contentType: file.type || "application/octet-stream",
          previewUrl,
          status: "uploading",
          progress: 0,
          fileId: null,
          error: null,
          attempt: new AbortController(),
          revokePreview: previewUrl === null ? () => undefined : () => objectUrls.revoke(previewUrl),
        };
        write(agent, [...entriesOf(agent), entry]);
        upload(agent, entry, port);
      }
    },
    retry: (agent, key, port) => {
      const failed = entriesOf(agent).find((entry) => entry.key === key);
      if (failed?.status !== "error") return;
      const entry: StagedEntry = {
        ...failed, status: "uploading", progress: 0, error: null, attempt: new AbortController(),
      };
      write(agent, entriesOf(agent).map((current) => current.key === key ? entry : current));
      upload(agent, entry, port);
    },
    remove: (agent, key, port) => {
      const target = entriesOf(agent).find((entry) => entry.key === key);
      if (target === undefined) return;
      get().drop(agent, [key]);
      if (target.fileId !== null && port !== undefined) void port.discard(target.fileId).catch(() => undefined);
    },
    take: (agent, keys) => {
      const taken = new Set(keys);
      const entries = entriesOf(agent);
      write(agent, entries.filter((entry) => !taken.has(entry.key)));
      return entries.filter((entry) => taken.has(entry.key));
    },
    putBack: (agent, entries) => {
      if (entries.length > 0) write(agent, [...entries, ...entriesOf(agent)]);
    },
    drop: (agent, keys) => {
      const dropped = new Set(keys);
      const entries = entriesOf(agent);
      if (!entries.some((entry) => dropped.has(entry.key))) return;
      write(agent, entries.filter((entry) => !dropped.has(entry.key)));
      for (const entry of entries) if (dropped.has(entry.key)) dispose(entry);
    },
    release: (agent) => get().drop(agent, entriesOf(agent).map((entry) => entry.key)),
    clear: () => {
      const entries = Object.values(get().byAgent).flatMap((list) => list ?? []);
      set({ byAgent: {} });
      for (const entry of entries) dispose(entry);
    },
  };
});
