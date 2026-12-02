"use client";

import type { Route } from "next";
import { useRouter } from "next/navigation";
import { useCallback, useEffect } from "react";

import { Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/format/utils";
import { FLEX, FLEX_1 } from "@/lib/layout/layout";
import { useStore } from "@/lib/state/store";

export default function InsightsPage() {
  const router = useRouter();
  const replace = useCallback((href: Route) => {
    router.replace(href);
  }, [router]);
  return <InsightsRedirectView replace={replace} />;
}

export function InsightsRedirectView({ replace }: { replace: (href: Route) => void }) {
  const openSettingsModal = useStore((s) => s.openSettingsModal);

  useEffect(() => {
    openSettingsModal({ anchor: "status" });
    replace("/");
  }, [openSettingsModal, replace]);

  return (
    <div className={cn("items-center justify-center", FLEX, FLEX_1)}>
      <Spinner className="size-5" />
    </div>
  );
}
