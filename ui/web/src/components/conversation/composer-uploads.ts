"use client";

import type { BrowserObjectUrls } from "@/lib/browser/browser";
import type { AgentUuid } from "@/lib/contracts/types";
import { useStagedUploads, type StagedAttachment } from "@/lib/state/staged-uploads";
import type { HostAttachmentUpload } from "@/lib/transport/host/live";

const NO_ATTACHMENTS: readonly StagedAttachment[] = [];

// The composer's view of its conversation's staged attachments (`lib/state/staged-uploads`).
export function useComposerUploads({
  agent,
  objectUrls,
  composerLocked,
  hostUploads,
}: {
  agent?: AgentUuid;
  objectUrls: BrowserObjectUrls;
  composerLocked: boolean;
  hostUploads?: HostAttachmentUpload;
}) {
  const attachments = useStagedUploads((s) => agent === undefined ? undefined : s.byAgent[agent]) ?? NO_ATTACHMENTS;
  const { stage, remove, retry, drop } = useStagedUploads.getState();

  const stageFiles = (files: readonly File[]) => {
    if (composerLocked || agent === undefined || hostUploads === undefined) return;
    stage(agent, files, hostUploads, objectUrls);
  };
  const removeAttachment = (key: string) => {
    if (!composerLocked && agent !== undefined) remove(agent, key, hostUploads);
  };
  const retryAttachment = (key: string) => {
    if (!composerLocked && agent !== undefined && hostUploads !== undefined) retry(agent, key, hostUploads);
  };
  const clearSubmittedAttachments = () => {
    if (agent !== undefined) drop(agent, attachments.map((att) => att.key));
  };

  const readyFileIds = attachments.flatMap((att) =>
    att.status === "ready" && att.fileId ? [att.fileId] : [],
  );
  const hasPendingStage = attachments.some(
    (att) => att.status === "uploading" || att.status === "error",
  );

  return {
    attachments,
    readyFileIds,
    hasPendingStage,
    stageFiles,
    removeAttachment,
    retryAttachment,
    clearSubmittedAttachments,
  };
}
