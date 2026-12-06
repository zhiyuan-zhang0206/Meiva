"use client";

import { useEffect, useState } from "react";

import { createLazyChunk } from "../lazy-chunk";

export { mayBeMarkdownMetadata } from "@/lib/markdown/streaming-repair";

export const defaultMarkdownChunk = createLazyChunk({
  name: "chat-markdown",
  importModule: () => import("./markdown-renderer"),
});

export function useMarkdownMetadataClassifier() {
  const [classifier, setClassifier] = useState<
    ((content: string) => boolean) | undefined | null
  >(
    () => defaultMarkdownChunk.peek()?.isMarkdownMetadataOnly,
  );
  useEffect(() => {
    if (classifier !== undefined) return;
    let mounted = true;
    void defaultMarkdownChunk.load().then(
      (module) => { if (mounted) setClassifier(() => module.isMarkdownMetadataOnly); },
      () => { if (mounted) setClassifier(null); },
    );
    return () => { mounted = false; };
  }, [classifier]);
  return classifier;
}
