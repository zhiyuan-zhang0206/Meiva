"use client";

import { useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";

import type { Browser, BrowserObjectUrls } from "@/lib/browser/browser";
import { useBrowser } from "@/lib/browser/browser-provider";

interface ObjectUrlEntry {
  blob: Blob;
  url: string;
  refs: number;
}

const MAX_IDLE_URLS = 48;
const MAX_IDLE_BYTES = 64 * 1024 * 1024;
const objectUrlCaches = new WeakMap<BrowserObjectUrls, Map<string, ObjectUrlEntry>>();

function getObjectUrlCache(objectUrls: BrowserObjectUrls) {
  let cache = objectUrlCaches.get(objectUrls);
  if (!cache) {
    cache = new Map();
    objectUrlCaches.set(objectUrls, cache);
  }
  return cache;
}

function readObjectUrl(objectUrls: BrowserObjectUrls, key: string, blob: Blob): ObjectUrlEntry {
  const cache = getObjectUrlCache(objectUrls);
  const previous = cache.get(key);
  if (previous?.blob === blob) return previous;
  if (previous?.refs === 0) objectUrls.revoke(previous.url);
  const entry = { blob, url: objectUrls.create(blob), refs: 0 };
  cache.delete(key);
  cache.set(key, entry);
  return entry;
}

function trimObjectUrls(objectUrls: BrowserObjectUrls) {
  const cache = getObjectUrlCache(objectUrls);
  let idleCount = 0;
  let idleBytes = 0;
  for (const [key, entry] of Array.from(cache).reverse()) {
    if (entry.refs > 0) continue;
    idleCount += 1;
    idleBytes += entry.blob.size;
    if (idleCount <= MAX_IDLE_URLS && idleBytes <= MAX_IDLE_BYTES) continue;
    cache.delete(key);
    objectUrls.revoke(entry.url);
  }
}

function retainObjectUrl(objectUrls: BrowserObjectUrls, cacheKey: string, entry: ObjectUrlEntry) {
  entry.refs += 1;
  return () => {
    entry.refs -= 1;
    if (entry.refs > 0) return;
    const cache = getObjectUrlCache(objectUrls);
    if (cache.get(cacheKey) !== entry) {
      objectUrls.revoke(entry.url);
      return;
    }
    cache.delete(cacheKey);
    cache.set(cacheKey, entry);
    queueMicrotask(() => trimObjectUrls(objectUrls));
  };
}

interface SharedRead {
  result: Promise<Blob>;
  abort: AbortController;
  waiting: number;
}

const sharedReads = new WeakMap<QueryClient, Map<string, SharedRead>>();

// meiva:note
// React Query cancels a fetch as soon as its last observer unmounts, and the row that replaces
// that observer (a sent message leaving the pending queue for the timeline) subscribes right
// after, in the same commit. So the read outlives the cancel by one task: a new fetch of the key
// takes it over, and it is aborted only if none does.
function sharedRead(client: QueryClient, key: string, signal: AbortSignal, read: (signal: AbortSignal) => Promise<Blob>) {
  const reads = sharedReads.get(client) ?? new Map<string, SharedRead>();
  sharedReads.set(client, reads);
  let shared = reads.get(key);
  if (!shared) {
    const abort = new AbortController();
    const created: SharedRead = { result: read(abort.signal), abort, waiting: 0 };
    const forget = () => {
      if (reads.get(key) === created) reads.delete(key);
    };
    void created.result.then(forget, forget);
    reads.set(key, created);
    shared = created;
  }
  const joined = shared;
  joined.waiting += 1;
  signal.addEventListener("abort", () => {
    joined.waiting -= 1;
    setTimeout(() => {
      if (joined.waiting > 0 || reads.get(key) !== joined) return;
      reads.delete(key);
      joined.abort.abort();
    }, 0);
  }, { once: true });
  return joined.result;
}

/** Holds bytes this page already has, so a file it just sent is drawn without reading it back. */
export function seedHostFile(client: QueryClient, scope: string, id: string, blob: Blob): void {
  client.setQueryData(["host-file", scope, id], blob);
}

const SVG_IMAGE_SCOPE = "workspace-svg-image";

async function readSvgImageBlob(
  browserFetch: Browser["fetch"],
  url: string,
  signal: AbortSignal,
): Promise<Blob> {
  const response = await browserFetch(url, { credentials: "same-origin", signal });
  if (!response.ok) {
    throw new Error(`HTTP ${String(response.status)}`);
  }
  const bytes = await response.blob();
  return new Blob([bytes], { type: "image/svg+xml" });
}

// meiva:note
// One key, one way to read it: every observer passes the reader, and `wanted` only says whether
// this one asks for the bytes. Observers of a key share its query, so a placeholder reader in one
// of them would be run by another one's refetch.
export function useHostFileUrl(
  scope: string,
  id: string,
  read: (signal: AbortSignal) => Promise<Blob>,
  wanted: boolean,
  options?: { readonly staleTime?: number; readonly refetchOnWindowFocus?: boolean },
) {
  const { objectUrls } = useBrowser();
  const client = useQueryClient();
  const cacheKey = `${scope}\0${id}`;
  const query = useQuery({
    queryKey: ["host-file", scope, id],
    queryFn: ({ signal }) => sharedRead(client, cacheKey, signal, read),
    enabled: wanted,
    staleTime: options?.staleTime ?? Infinity,
    refetchOnWindowFocus: options?.refetchOnWindowFocus,
    gcTime: 10 * 60_000,
    retry: false,
  });
  const entry = query.data ? readObjectUrl(objectUrls, cacheKey, query.data) : null;
  useLayoutEffect(() => {
    if (entry) return retainObjectUrl(objectUrls, cacheKey, entry);
  }, [cacheKey, entry, objectUrls]);
  return {
    url: entry?.url ?? null,
    error: query.error,
    fetching: query.isFetching,
    retry: query.refetch,
  };
}

// meiva:note
// Workspace SVGs are served as `application/octet-stream` with `nosniff` so opening or
// downloading one cannot run script on the app's origin. Browsers only decode an SVG in
// `<img>` (where script and external loads are disabled by spec) when its MIME is
// `image/svg+xml`, so fetch the bytes and wrap them in a dedicated cache scope.
export function useSvgImageUrl(
  url: string | undefined,
  enabled: boolean,
  options?: { readonly staleTime?: number },
) {
  const { fetch: browserFetch } = useBrowser();
  const read = useCallback(
    (signal: AbortSignal) =>
      url
        ? readSvgImageBlob(browserFetch, url, signal)
        : Promise.reject(new Error("Missing image URL")),
    [browserFetch, url],
  );
  return useHostFileUrl(SVG_IMAGE_SCOPE, url ?? "", read, Boolean(url) && enabled, {
    staleTime: options?.staleTime ?? 0,
    refetchOnWindowFocus: false,
  });
}

export function useHostFileSave(url: string | null) {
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
