"use client";

import type { BrowserObjectUrls } from "@/lib/browser/browser";
import type { AgentUuid, SentFile } from "@/lib/contracts/types";
import { useStagedUploads, type StagedAttachment } from "@/lib/state/staged-uploads";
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
  const takeSubmittedAttachments = () =>
    agent === undefined ? [] : take(agent, attachments.map((att) => att.key));

  const readyFiles: SentFile[] = attachments.flatMap((att) =>
    att.status === "ready" && att.fileId
      ? [{ id: att.fileId, name: att.name, size: att.size, contentType: att.contentType, blob: att.file }]
      : [],
  );
  const hasPendingStage = attachments.some(
    (att) => att.status === "uploading" || att.status === "error",
  );

  return {
    attachments,
    readyFiles,
    hasPendingStage,
    stageFiles,
    removeAttachment,
    retryAttachment,
    takeSubmittedAttachments,
  };
}
