"use client";

// Login page — full-screen centered form.

import { useTranslations } from "next-intl";
import { useRouter } from "next/navigation";
import { useCallback, useEffect } from "react";

import { LoginForm } from "@/components/auth/login-form";
import { ScrollArea } from "@/components/ui/scroll-area";
import { useAuth } from "@/lib/auth/auth-context";
import { useBrowser } from "@/lib/browser/browser-provider";
import { readConversationAlias } from "@/lib/browser/navigation/navigation";
import { useFrozenChat } from "@/lib/transport/transport-context";
import { FLEX, FLEX_1, MIN_H_0 } from "@/lib/layout/layout";
import { cn } from "@/lib/format/utils";

// meiva:note
// `redirectHome` sends an already-authenticated session back to the conversation; the route builds
// it from the router.
// meiva:link ui/web/src/docs/frontend-state/frontend-state.md
export interface LoginPageViewProps {
  status: ReturnType<typeof useAuth>["status"];
  redirectHome: () => void;
}

// meiva:note
// This route is the login page's composition root: it reads the session and the router and hands
// the shell the two things the shell acts on, so a test renders the shell with a status and a spy
// instead of replacing the auth module and `next/navigation`.
// meiva:link ui/web/src/docs/frontend-state/frontend-state.md
export default function LoginPage() {
  const { status } = useAuth();
  const router = useRouter();
  const browser = useBrowser();
  const frozenChat = useFrozenChat();
  const redirectHome = useCallback(() => {
    const search = browser.navigation.location()?.search ?? "";
    const alias = frozenChat && new URLSearchParams(search).has("agent_id") ? (readConversationAlias(search) ?? "") : null;
    router.replace(alias === null ? "/" : `/?agent_id=${alias}`);
  }, [router, browser, frozenChat]);
  return <LoginPageView status={status} redirectHome={redirectHome} />;
}

export function LoginPageView({ status, redirectHome }: LoginPageViewProps) {
  const t = useTranslations("login");

  // meiva:note
  // Redirect to home if already authenticated.
  // meiva:link ui/web/src/docs/frontend-state/frontend-state.md
  useEffect(() => {
    if (status === "authenticated") {
      redirectHome();
    }
  }, [status, redirectHome]);

  if (status === "loading") {
    return (
      <div className={cn("p-4", FLEX, FLEX_1, MIN_H_0)}>
        <p className="m-auto text-muted-foreground">{t("checkingSession")}</p>
      </div>
    );
  }

  return (
    // meiva:note
    // Size from the root flex column (a `flex-1 min-h-0` ScrollArea) and center with `m-auto`
    // rather than `min-h-screen items-center`: on iOS/iPadOS `min-h-screen` stays at the full
    // layout height while `VisualViewportHeightSync` shrinks `<html>` above the keyboard, which
    // buried the password input and Sign in button behind the keyboard with root scroll locked.
    <ScrollArea className={cn(FLEX_1, MIN_H_0)} viewportClassName="flex [&>div]:m-auto">
      <div className="p-4">
        <div className="mx-auto w-full max-w-sm space-y-6 rounded-lg border bg-card p-6 shadow-sm sm:p-8">
          <div className="space-y-2 text-center">
            <h1 className="text-2xl font-semibold tracking-tight">Meiva</h1>
            <p className="text-sm text-muted-foreground">
              {t("enterPassword")}
            </p>
          </div>
          <LoginForm />
        </div>
      </div>
    </ScrollArea>
  );
}
