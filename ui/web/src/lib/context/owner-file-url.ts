"use client";

import { useQuery } from "@tanstack/react-query";
import { useCallback, useEffect, useRef, useState } from "react";

import { useBrowser } from "@/lib/browser/browser-provider";

export function useOwnerFileUrl(scope: string, key: string, download?: (signal: AbortSignal) => Promise<Blob>) {
  const { objectUrls } = useBrowser();
  const [preview, setPreview] = useState<{ scope: string; key: string; url: string } | null>(null);
  const query = useQuery({
    queryKey: ["owner-file", scope, key],
    queryFn: ({ signal }) => {
      if (!download) throw new Error("File action is unavailable.");
      return download(signal);
    },
    enabled: download !== undefined,
    staleTime: Infinity,
    gcTime: 0,
    retry: false,
  });
  const blob = query.data;
  const enabled = download !== undefined;
  useEffect(() => {
    if (!blob || !enabled) return;
    let current = true;
    let url: string | undefined;
    queueMicrotask(() => {
      if (!current) return;
      url = objectUrls.create(blob);
      setPreview({ scope, key, url });
    });
    return () => {
      current = false;
      if (url !== undefined) objectUrls.revoke(url);
    };
  }, [blob, enabled, key, objectUrls, scope]);
  return {
    url: enabled && preview?.scope === scope && preview.key === key ? preview.url : null,
    error: query.error,
    retry: query.refetch,
  };
}

export function useOwnerFileSave(url: string | null) {
  const [link, setLink] = useState<HTMLAnchorElement | null>(null);
  const waiting = useRef(false);
  const wait = useCallback(() => { waiting.current = true; }, []);
  useEffect(() => {
    if (!url || !link || !waiting.current) return;
    waiting.current = false;
    link.click();
  }, [link, url]);
  return { connect: setLink, wait };
}
