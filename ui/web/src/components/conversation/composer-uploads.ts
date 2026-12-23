"use client";

import type { BrowserObjectUrls } from "@/lib/browser/browser";
import type { AgentUuid, SentFile } from "@/lib/contracts/types";
import { sentFile, useStagedUploads, type StagedAttachment } from "@/lib/state/staged-uploads";
import type { HostAttachmentUpload } from "@/lib/transport/host/live";

const NO_ATTACHMENTS: readonly StagedAttachment[] = [];

// The composer's view of its conversation's staged attachments (`lib/state/staged-uploads`).
export function useComposerUploads({
  agent,
  objectUrls,
  hostUploads,
}: {
  agent?: AgentUuid;
  objectUrls: BrowserObjectUrls;
  hostUploads?: HostAttachmentUpload;
}) {
  const attachments = useStagedUploads((s) => agent === undefined ? undefined : s.byAgent[agent]) ?? NO_ATTACHMENTS;
  const { stage, remove, retry, take } = useStagedUploads.getState();

  const stageFiles = (files: readonly File[]) => {
    if (agent === undefined || hostUploads === undefined) return;
    stage(agent, files, hostUploads, objectUrls);
  };
  const removeAttachment = (key: string) => {
    if (agent !== undefined) remove(agent, key, hostUploads);
  };
  const retryAttachment = (key: string) => {
    if (agent !== undefined && hostUploads !== undefined) retry(agent, key, hostUploads);
  };
  /** Takes the attachments for a send; a file still uploading carries what to wait for. */
  const takeSubmittedAttachments = () => {
    if (agent === undefined) return { taken: [], files: [] };
    const taken = take(agent, attachments.map((att) => att.key));
    const files = taken.map((entry): SentFile => {
      if (entry.status === "ready") return sentFile(entry);
      const upload = useStagedUploads.getState().uploaded(agent, [entry.key]).then(([file]) => file);
      // Its failure is handled where it is awaited, which may be after earlier messages have gone.
      void upload.catch(() => undefined);
      return { ...sentFile(entry), upload };
    });
    return { taken, files };
  };

  const hasFailedStage = attachments.some((att) => att.status === "error");

  return {
    attachments,
    hasFailedStage,
    stageFiles,
    removeAttachment,
    retryAttachment,
    takeSubmittedAttachments,
  };
}
