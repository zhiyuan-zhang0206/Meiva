"use client";

import { useCallback, useEffect, useRef, useState, type RefObject } from "react";

import type { StagedAttachment } from "@/components/conversation/composer-helpers";
import type { BrowserObjectUrls } from "@/lib/browser/browser";
import { errMsg } from "@/lib/contracts/errors";
import { isRasterImageType } from "@/lib/format/utils";
import type { HostAttachmentUpload } from "@/lib/transport/frozen-chat/live";
import { newOperationKey } from "@/lib/transport/operation-key";

export interface StageQueueBatch {
  readonly seq: number;
  readonly files: readonly File[];
}

// meiva:note
// The composer's attachments are staged on the conversation's host (`hostUploads`): each file
// uploads as soon as it is chosen, a ready one is sent by id with the message, and one the reader
// removes, or that is left behind when the composer unmounts (the page keys it by conversation),
// is discarded on the host.
// meiva:link ui/web/src/docs/frontend-components/frontend-components.md
export function useComposerUploads({
  objectUrls,
  composerLocked,
  sendingRef,
  stageQueue,
  hostUploads,
}: {
  objectUrls: BrowserObjectUrls;
  composerLocked: boolean;
  sendingRef: RefObject<boolean>;
  stageQueue?: StageQueueBatch | null;
  hostUploads?: HostAttachmentUpload;
}) {
  const [attachments, setAttachments] = useState<StagedAttachment[]>([]);
  const attachmentsRef = useRef<StagedAttachment[]>(attachments);
  useEffect(() => {
    attachmentsRef.current = attachments;
  }, [attachments]);

  const prevHostUploadsRef = useRef(hostUploads);
  const imagePreviewsRef = useRef(new Map<string, string>());
  const stageControllersRef = useRef(new Map<string, AbortController>());

  useEffect(() => {
    for (const [key, previewUrl] of imagePreviewsRef.current) {
      if (!attachments.some((att) => att.key === key)) {
        objectUrls.revoke(previewUrl);
        imagePreviewsRef.current.delete(key);
      }
    }
  }, [attachments, objectUrls]);

  useEffect(() => {
    const previews = imagePreviewsRef.current;
    const controllers = stageControllersRef.current;
    return () => {
      for (const controller of controllers.values()) controller.abort();
      controllers.clear();
      for (const previewUrl of previews.values()) objectUrls.revoke(previewUrl);
      previews.clear();
    };
  }, [objectUrls]);

  const discardReadyUploads = useCallback((uploads: HostAttachmentUpload | undefined) => {
    if (sendingRef.current || uploads === undefined) return;
    for (const att of attachmentsRef.current) {
      if (att.status !== "ready" || !att.fileId) continue;
      void uploads.discard(att.fileId).catch(() => undefined);
    }
  }, [sendingRef]);

  useEffect(() => () => {
    discardReadyUploads(prevHostUploadsRef.current);
  }, [discardReadyUploads]);

  const runStageUpload = useCallback(
    (key: string, file: File) => {
      if (hostUploads === undefined) return;
      const uploads = hostUploads;
      const controller = new AbortController();
      stageControllersRef.current.set(key, controller);
      const progress = (pct: number) => setAttachments((prev) =>
        prev.map((att) => att.key === key ? { ...att, progress: pct } : att),
      );
      uploads.stage(file, progress, controller.signal)
        .then((staged) => {
          stageControllersRef.current.delete(key);
          const stillPresent =
            !controller.signal.aborted &&
            attachmentsRef.current.some((att) => att.key === key);
          if (!stillPresent) {
            void uploads.discard(staged.file_id).catch(() => undefined);
            return;
          }
          setAttachments((prev) =>
            prev.map((att) =>
              att.key === key
                ? {
                    ...att,
                    status: "ready" as const,
                    progress: 100,
                    fileId: staged.file_id,
                    name: staged.name,
                    size: staged.size,
                    contentType: staged.content_type,
                    error: null,
                  }
                : att,
            ),
          );
        })
        .catch((err: unknown) => {
          stageControllersRef.current.delete(key);
          if (controller.signal.aborted) return;
          const message = errMsg(err);
          setAttachments((prev) =>
            prev.map((att) =>
              att.key === key ? { ...att, status: "error" as const, error: message } : att,
            ),
          );
        });
    },
    [hostUploads],
  );

  const stageFiles = useCallback(
    (files: readonly File[]) => {
      if (composerLocked || files.length === 0 || hostUploads === undefined) return;
      for (const file of files) {
        const previewUrl = isRasterImageType(file.type) ? objectUrls.create(file) : null;
        const key = previewUrl ?? `att-${newOperationKey()}`;
        if (previewUrl !== null) imagePreviewsRef.current.set(key, previewUrl);
        const entry: StagedAttachment = {
          key,
          file,
          name: file.name,
          size: file.size,
          contentType: file.type || "application/octet-stream",
          previewUrl,
          status: "uploading",
          progress: 0,
          fileId: null,
          error: null,
        };
        setAttachments((prev) => [...prev, entry]);
        runStageUpload(key, file);
      }
    },
    [composerLocked, hostUploads, objectUrls, runStageUpload],
  );

  const lastStageSeqRef = useRef<number | null>(null);
  useEffect(() => {
    if (!stageQueue || stageQueue.seq === lastStageSeqRef.current) return;
    lastStageSeqRef.current = stageQueue.seq;
    stageFiles(stageQueue.files);
  }, [stageQueue, stageFiles]);

  useEffect(() => {
    prevHostUploadsRef.current = hostUploads;
  }, [hostUploads]);

  const removeAttachment = useCallback(
    (key: string) => {
      if (composerLocked) return;
      const target = attachmentsRef.current.find((att) => att.key === key);
      setAttachments((prev) => prev.filter((att) => att.key !== key));
      const controller = stageControllersRef.current.get(key);
      if (controller) {
        controller.abort();
        stageControllersRef.current.delete(key);
        return;
      }
      if (target?.status === "ready" && target.fileId && hostUploads) {
        void hostUploads.discard(target.fileId).catch(() => undefined);
      }
    },
    [composerLocked, hostUploads],
  );

  const retryAttachment = useCallback(
    (key: string) => {
      if (composerLocked) return;
      const target = attachmentsRef.current.find((att) => att.key === key);
      if (target?.status !== "error" || !target.file) return;
      setAttachments((prev) =>
        prev.map((att) =>
          att.key === key ? { ...att, status: "uploading" as const, progress: 0, error: null } : att,
        ),
      );
      runStageUpload(target.key, target.file);
    },
    [composerLocked, runStageUpload],
  );

  const clearSubmittedAttachments = useCallback(() => {
    setAttachments([]);
  }, []);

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
