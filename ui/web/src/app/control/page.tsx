"use client";

import type { Route } from "next";
import { useRouter } from "next/navigation";
import { useCallback, useEffect } from "react";

import { Spinner } from "@/components/ui/spinner";
import { useBrowser } from "@/lib/browser/browser-provider";
import { cn } from "@/lib/format/utils";
import { FLEX, FLEX_1 } from "@/lib/layout/layout";
import { useStore } from "@/lib/state/store";

function parseScheduleId(search: string): number | null {
  const raw = new URLSearchParams(search).get("schedule");
  if (raw === null || !/^\d+$/.test(raw)) return null;
  const parsed = Number.parseInt(raw, 10);
  return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : null;
}

export default function ControlPage() {
  const router = useRouter();
  const replace = useCallback((href: Route) => {
    router.replace(href);
  }, [router]);
  return <ControlRedirectView replace={replace} />;
}

export function ControlRedirectView({ replace }: { replace: (href: Route) => void }) {
  const browser = useBrowser();
  const openSettingsModal = useStore((s) => s.openSettingsModal);

  useEffect(() => {
    const loc = browser.navigation.location();
    const rawHash = loc?.hash.slice(1) ?? "";
    const anchor = rawHash.length > 0 ? rawHash : "config";
    const scheduleId = loc ? parseScheduleId(loc.search) : null;
    openSettingsModal({ anchor, scheduleId });
    replace("/");
  }, [browser, openSettingsModal, replace]);

  return (
    <div className={cn("items-center justify-center", FLEX, FLEX_1)}>
      <Spinner className="size-5" />
    </div>
  );
}
