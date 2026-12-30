"use client";

import { create } from "zustand";

import type { BrowserObjectUrls } from "../browser/browser";
import { errMsg } from "../contracts/errors";
import type { AgentUuid, SentFile } from "../contracts/types";
import { isRasterImageType } from "../format/utils";
import type { HostAttachmentUpload } from "../transport/host/live";
import { newOperationKey } from "../transport/operation-key";

// meiva:note
// Attachments belong to a conversation, not to the composer that shows them: each file uploads as
// soon as it is chosen and keeps uploading while the composer is unmounted. A send may take an
// entry before its upload has finished; it then keeps uploading out of the composer until the
// message has gone or come back. An entry is forgotten when it is sent, removed, its Agent is
// gone, or the session ends. An upload that gets nowhere for `UPLOAD_STALL_MS` fails, so a
// message waiting for it, and those queued behind that one, are not held for ever.
// meiva:link ui/web/src/docs/frontend-components/frontend-components.md
/** The longest an upload may go without the host taking another part of the file. */
export const UPLOAD_STALL_MS = 60_000;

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
  /** Identifies the staged bytes across retries of this entry. */
  readonly uploadId: string;
  /** The current upload attempt; a settled attempt that no longer matches is ignored. */
  readonly attempt: AbortController;
  readonly revokePreview: () => void;
}

export interface StagedUploads {
  readonly byAgent: Readonly<Record<string, readonly StagedEntry[] | undefined>>;
  /** Entries a send has taken and not yet finished with. */
  readonly taken: Readonly<Record<string, readonly StagedEntry[] | undefined>>;
  stage: (agent: AgentUuid, files: readonly File[], port: HostAttachmentUpload, objectUrls: BrowserObjectUrls) => void;
  retry: (agent: AgentUuid, key: string, port: HostAttachmentUpload) => void;
  /** Marks rejected files for re-upload while keeping their draft entries. */
  invalidate: (agent: AgentUuid, fileIds: readonly string[], reason: string) => void;
  remove: (agent: AgentUuid, key: string, port: HostAttachmentUpload | undefined) => void;
  /** Takes entries out of the composer for a send; their uploads and previews live on. */
  take: (agent: AgentUuid, keys: readonly string[]) => readonly StagedEntry[];
  /** Resolves once every taken entry is uploaded; rejects, naming the file, if one is not. */
  uploaded: (agent: AgentUuid, keys: readonly string[]) => Promise<readonly SentFile[]>;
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

/** A file of a message: under its host ID once uploaded, else under the entry's own key. */
export const sentFile = (entry: StagedEntry): SentFile => ({
  id: entry.fileId ?? entry.key,
  name: entry.name,
  size: entry.size,
  contentType: entry.contentType,
  blob: entry.file,
});

export const useStagedUploads = create<StagedUploads>()((set, get, store) => {
  const entriesOf = (agent: AgentUuid) => get().byAgent[agent] ?? [];
  const takenOf = (agent: AgentUuid) => get().taken[agent] ?? [];
  const write = (agent: AgentUuid, entries: readonly StagedEntry[]) =>
    set((s) => ({ byAgent: { ...s.byAgent, [agent]: entries } }));
  const writeTaken = (agent: AgentUuid, entries: readonly StagedEntry[]) =>
    set((s) => ({ taken: { ...s.taken, [agent]: entries } }));

  // False when the attempt was superseded: its entry is gone or was restarted.
  function settle(agent: AgentUuid, attempt: AbortController, patch: Partial<StagedEntry>): boolean {
    const patched = (entries: readonly StagedEntry[]) =>
      entries.map((entry) => entry.attempt === attempt ? { ...entry, ...patch } : entry);
    if (entriesOf(agent).some((entry) => entry.attempt === attempt)) write(agent, patched(entriesOf(agent)));
    else if (takenOf(agent).some((entry) => entry.attempt === attempt)) writeTaken(agent, patched(takenOf(agent)));
    else return false;
    return true;
  }

  function upload(agent: AgentUuid, entry: StagedEntry, port: HostAttachmentUpload): void {
    const { attempt, file, uploadId } = entry;
    let stall: ReturnType<typeof setTimeout>;
    const watch = () => {
      clearTimeout(stall);
      stall = setTimeout(() => {
        settle(agent, attempt, { status: "error", error: "The upload stalled." });
        attempt.abort();
      }, UPLOAD_STALL_MS);
    };
    attempt.signal.addEventListener("abort", () => clearTimeout(stall), { once: true });
    watch();
    const onProgress = (progress: number) => {
      if (attempt.signal.aborted) return;
      watch();
      settle(agent, attempt, { progress });
    };
    port.stage(file, onProgress, attempt.signal, uploadId).then(
      (staged) => {
        clearTimeout(stall);
        const kept = !attempt.signal.aborted && settle(agent, attempt, {
          status: "ready",
          progress: 100,
          fileId: staged.file_id,
          name: staged.name,
          size: staged.size,
          contentType: staged.content_type,
          error: null,
        });
        // A retry can still own this upload after its stalled attempt comes back.
        if (!kept && ![...entriesOf(agent), ...takenOf(agent)].some((current) => current.uploadId === uploadId)) {
          void port.discard(staged.file_id).catch(() => undefined);
        }
      },
      (error: unknown) => {
        clearTimeout(stall);
        // A stalled attempt has already said why.
        if (!attempt.signal.aborted) settle(agent, attempt, { status: "error", error: errMsg(error) });
      },
    );
  }

  return {
    byAgent: {},
    taken: {},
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
          uploadId: newOperationKey(),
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
    invalidate: (agent, fileIds, reason) => {
      const rejected = new Set(fileIds);
      const invalidateEntry = (entry: StagedEntry): StagedEntry =>
        entry.fileId !== null && rejected.has(entry.fileId)
          ? { ...entry, status: "error", progress: 0, fileId: null, uploadId: newOperationKey(), error: reason }
          : entry;
      set((s) => ({
        byAgent: { ...s.byAgent, [agent]: s.byAgent[agent]?.map(invalidateEntry) },
        taken: { ...s.taken, [agent]: s.taken[agent]?.map(invalidateEntry) },
      }));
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
      const moved = entries.filter((entry) => taken.has(entry.key));
      if (moved.length === 0) return moved;
      write(agent, entries.filter((entry) => !taken.has(entry.key)));
      writeTaken(agent, [...takenOf(agent), ...moved]);
      return moved;
    },
    uploaded: (agent, keys) => new Promise((resolve, reject) => {
      const settled = (): boolean => {
        const held = takenOf(agent);
        const entries = keys.map((key) => held.find((entry) => entry.key === key));
        const failed = entries.findIndex((entry) => entry === undefined || entry.status === "error");
        if (failed >= 0) {
          reject(new Error(`${entries[failed]?.name ?? "An attachment"} didn't upload.`));
        } else if (entries.every((entry) => entry?.status === "ready")) {
          resolve(entries.flatMap((entry) => entry ? [sentFile(entry)] : []));
        } else return false;
        return true;
      };
      if (settled()) return;
      const unsubscribe = store.subscribe(() => { if (settled()) unsubscribe(); });
    }),
    putBack: (agent, returned) => {
      const keys = new Set(returned.map((entry) => entry.key));
      const held = takenOf(agent);
      // As they are now: an upload may have finished or failed since the send took them.
      const back = held.filter((entry) => keys.has(entry.key));
      if (back.length === 0) return;
      writeTaken(agent, held.filter((entry) => !keys.has(entry.key)));
      write(agent, [...back, ...entriesOf(agent)]);
    },
    drop: (agent, keys) => {
      const dropped = new Set(keys);
      const gone = [...entriesOf(agent), ...takenOf(agent)].filter((entry) => dropped.has(entry.key));
      if (gone.length === 0) return;
      write(agent, entriesOf(agent).filter((entry) => !dropped.has(entry.key)));
      writeTaken(agent, takenOf(agent).filter((entry) => !dropped.has(entry.key)));
      for (const entry of gone) dispose(entry);
    },
    release: (agent) => get().drop(agent, [...entriesOf(agent), ...takenOf(agent)].map((entry) => entry.key)),
    clear: () => {
      const entries = [...Object.values(get().byAgent), ...Object.values(get().taken)].flatMap((list) => list ?? []);
      set({ byAgent: {}, taken: {} });
      for (const entry of entries) dispose(entry);
    },
  };
});
