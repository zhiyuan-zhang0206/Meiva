"use client";

import { onlineManager } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { useEffect, useState, useSyncExternalStore } from "react";

import { Button } from "@/components/ui/button";
import { cn } from "@/lib/format/utils";
import { FLEX } from "@/lib/layout/layout";
import { useBrowser } from "@/lib/browser/browser-provider";
import type { DeployState } from "@/lib/transport/deploy-state";

interface DeployBannerProps {
  state: DeployState;
  locale: "en" | "zh";
  reconnect: (signal: AbortSignal) => Promise<unknown>;
  webRelease: (signal: AbortSignal) => Promise<string | null>;
  reload: () => void;
}

function retry(work: (signal: AbortSignal) => Promise<boolean>, delay: number) {
  const stop = new AbortController();
  let timer: ReturnType<typeof setTimeout>;
  async function attempt() {
    const signal = AbortSignal.any([stop.signal, AbortSignal.timeout(5_000)]);
    const done = await work(signal).catch(() => false);
    if (!done && !stop.signal.aborted) {
      delay = Math.min(Math.max(1_000, delay * 2), 8_000);
      timer = setTimeout(() => void attempt(), delay);
    }
  }
  timer = setTimeout(() => void attempt(), delay);
  return () => {
    stop.abort();
    clearTimeout(timer);
  };
}

export function DeployBanner({ state, locale, reconnect, webRelease, reload }: DeployBannerProps) {
  const t = useTranslations("common");
  const { session } = useBrowser();
  const { phase, release, draft, offerRefresh, retry: disconnected } = useSyncExternalStore(
    state.subscribe, state.getSnapshot, state.getSnapshot,
  );
  const [manual, setManual] = useState(false);
  const [reloadBlocked, setReloadBlocked] = useState(false);
  const refreshAvailable = phase === "updated" || (phase === "ready" && offerRefresh);
  const blocked = draft === "attachments" || draft === "unsaved";
  const paused = phase === "updating" || phase === "reconnecting";

  useEffect(() => {
    if (!paused) return;
    onlineManager.setOnline(false);
    return () => onlineManager.setOnline(true);
  }, [paused]);

  useEffect(() => {
    if (!disconnected) return;
    return retry(async (signal) => {
      await reconnect(signal);
      if (!signal.aborted) state.connected();
      return true;
    }, 1_000);
  }, [disconnected, reconnect, state]);

  useEffect(() => {
    if (!refreshAvailable || blocked || (!manual && (offerRefresh || draft !== "empty"))) return;
    return retry(async (signal) => {
      const loaded = await webRelease(signal);
      if (signal.aborted) return true;
      // The host returns before the corresponding Web process finishes starting.
      if (release !== null && loaded !== release) {
        // A healthy headerless Web can be either the previous process or a rollback.
        if (loaded === null) await reconnect(signal);
        return false;
      }
      const current = state.getSnapshot();
      if (current.release !== release || current.offerRefresh !== offerRefresh) return true;
      if (current.draft !== "empty" && !(manual && current.draft === "saved")) return true;

      const key = `meiva-deploy-reload:${loaded ?? "unknown"}`;
      if ((!manual && session.read(key).state !== "absent") ||
          (session.write(key, "1") !== "stored" && !manual)) {
        setReloadBlocked(true);
        return true;
      }
      reload();
      return true;
    }, manual ? 0 : 400);
  }, [blocked, draft, manual, offerRefresh, reconnect, refreshAvailable, release, reload, session, state, webRelease]);

  if (phase === "ready" && !offerRefresh) return null;
  return (
    <div lang={locale} className={cn(
      "shrink-0 items-center justify-between gap-3 border-b border-border bg-muted/40 px-4 py-2 text-sm text-foreground",
      FLEX,
    )}>
      {(phase !== "ready" || blocked) && (
        <span role="status">
          {phase !== "ready" && t(
            phase === "updating" ? "deployUpdating" : phase === "reconnecting" ? "deployReconnecting" : "deployUpdated",
          )}
          {refreshAvailable && blocked && (
            <span className="block">{t(draft === "attachments" ? "deployAttachmentDraft" : "deployDraftSaveFailed")}</span>
          )}
        </span>
      )}
      {refreshAvailable && (offerRefresh || draft !== "empty" || reloadBlocked) && (
        <Button size="sm" variant="secondary" disabled={blocked} onClick={() => setManual(true)}>
          {t("deployRefresh")}
        </Button>
      )}
    </div>
  );
}
