"use client";

// AuthGuard — redirects to /login when not authenticated.
//
// Wrap around pages that require authentication. The login page itself
// should NOT be wrapped — it reads auth state directly.
//
import { useEffect, type ReactNode } from "react";

import { TelemetryPageView } from "@/lib/telemetry/telemetry-page-view";
import { useAuth } from "@/lib/auth/auth-context";
import { FLEX, FLEX_1, MIN_H_0 } from "@/lib/layout/layout";
import { cn } from "@/lib/format/utils";
import { Spinner } from "@/components/ui/spinner";
import { useBrowser } from "@/lib/browser/browser-provider";
import { readConversationAlias } from "@/lib/browser/navigation/navigation";
import { useFrozenChat } from "@/lib/transport/transport-context";
import { useNavigation } from "@/lib/browser/navigation/navigation-provider";

export function AuthGuard({ children }: { children: ReactNode }) {
  const { status } = useAuth();
  const navigation = useNavigation();
  const browser = useBrowser();
  const frozenChat = useFrozenChat();

  const isLoginPage = navigation.pathname() === "/login";

  // meiva:note
  // A redirect replaces the entry: the page the guard refused must not come back with the browser's
  // back button.
  useEffect(() => {
    if (status === "unauthenticated" && !isLoginPage) {
      const search = browser.navigation.location()?.search ?? "";
      const alias = frozenChat && navigation.pathname() === "/" && new URLSearchParams(search).has("agent_id")
        ? (readConversationAlias(search) ?? "") : null;
      navigation.replace(alias === null ? "/login" : `/login?agent_id=${alias}`);
    }
  }, [status, isLoginPage, navigation, browser, frozenChat]);

  // Show nothing while checking auth (avoids flash of unprotected content)
  if (status === "loading") {
    return (
      <div className={cn("items-center justify-center", FLEX, FLEX_1, MIN_H_0)}>
        <Spinner className="size-6 text-primary" />
      </div>
    );
  }

  // On login page, always show children (login form handles its own redirect)
  if (isLoginPage) return <>{children}</>;

  // Authenticated — show the app. TelemetryPageView (page-view tracking)
  // lives here so only the authenticated surface is tracked, never the
  // login page or the pre-auth loading state.
  if (status === "authenticated") {
    return (
      <>
        {children}
        {!frozenChat && <TelemetryPageView />}
      </>
    );
  }

  // Unauthenticated + not login page — show nothing while redirecting.
  return null;
}
