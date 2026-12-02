"use client";

// /control#guide — the Meiva Guide entry. Describe an operations task in natural
// language and it spawns an meiva-guide agent (POST /api/keyed/v1/guide/draft), then jumps
// to that conversation to finish it. Mirrors the Schedules page's writer entry:

import { useMutation } from "@tanstack/react-query";
import { Sparkles } from "lucide-react";
import type { Route } from "next";
import { useTranslations } from "next-intl";
import { useRouter } from "next/navigation";
import { useCallback, useState } from "react";

import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import { Input } from "@/components/ui/input";
import { errMsg } from "@/lib/contracts/errors";
import { useStore } from "@/lib/state/store";
import { FLEX } from "@/lib/layout/layout";
import { cn } from "@/lib/format/utils";
import { useApi } from "@/lib/transport/transport-context";
import { isImeComposition } from "@/lib/input/enter-to-send";

// meiva:note
// This route is the guide page's composition root: it reads the router and hands the shell a
// `navigate`, so a test passes a spy instead of replacing `next/navigation`.
// meiva:link ui/web/src/docs/frontend-state/frontend-state.md
export default function GuidePage() {
  return <GuidePanel />;
}

export function GuidePanel({ onDone }: { onDone?: () => void }) {
  const router = useRouter();
  const navigate = useCallback((href: Route) => {
    if (onDone && href === "/") {
      onDone();
      return;
    }
    router.push(href);
  }, [onDone, router]);
  return <GuidePageView navigate={navigate} />;
}

export interface GuidePageViewProps {
  navigate: (href: Route) => void;
}

export function GuidePageView({ navigate }: GuidePageViewProps) {
  const client = useApi();
  const t = useTranslations("guide");
  const showToast = useStore((s) => s.showToast);
  const setActiveId = useStore((s) => s.setActiveId);
  const [nl, setNl] = useState("");

  const draftMutation = useMutation({
    mutationFn: (text: string) => client.draftGuide(text),
    retry: false,
    onSuccess: (res) => {
      setNl("");
      setActiveId(res.agent_id);
      showToast(t("created", { id: res.agent_id }));
      navigate("/");
    },
    onError: (err: unknown) => showToast(t("failed", { error: errMsg(err) })),
  });

  const submit = () => {
    if (nl.trim() && !draftMutation.isPending) draftMutation.mutate(nl.trim());
  };

  return (
    <div className="space-y-2">
      <p className="text-xs text-muted-foreground">
        {t("intro")}
      </p>
      <div className={cn("items-center gap-2", FLEX)}>
        <Input
          className="h-8 text-xs"
          placeholder={t("describeTask")}
          value={nl}
          onChange={(e) => setNl(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !isImeComposition(e)) submit();
          }}
        />
        <Button type="button" size="sm" disabled={!nl.trim() || draftMutation.isPending} onClick={submit}>
          {draftMutation.isPending ? (
            <Spinner className="mr-1 size-3.5" />
          ) : (
            <Sparkles className="size-3.5 mr-1" />
          )}
          {t("ask")}
        </Button>
      </div>
    </div>
  );
}
