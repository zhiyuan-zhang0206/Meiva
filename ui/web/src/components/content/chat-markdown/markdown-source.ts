"use client";

import { useEffect, useState } from "react";

import { createLazyChunk } from "../lazy-chunk";

export const defaultMarkdownChunk = createLazyChunk({
  name: "chat-markdown",
  importModule: () => import("./markdown-renderer"),
});

export function useMarkdownMetadataClassifier() {
  const [classifier, setClassifier] = useState(
    () => defaultMarkdownChunk.peek()?.isMarkdownMetadataOnly,
  );
  useEffect(() => {
    if (classifier !== undefined) return;
    let mounted = true;
    void defaultMarkdownChunk.load().then(
      (module) => { if (mounted) setClassifier(() => module.isMarkdownMetadataOnly); },
      () => undefined,
    );
    return () => { mounted = false; };
  }, [classifier]);
  return classifier;
}
