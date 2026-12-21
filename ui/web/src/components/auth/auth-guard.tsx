"use client";

// AuthGuard — redirects to /login when not authenticated.
//
// Wrap around pages that require authentication. The login page itself
// should NOT be wrapped — it reads auth state directly.
//
import { useEffect, type ReactNode } from "react";

import { useAuth } from "@/lib/auth/auth-context";
import { FLEX_1, FLEX_COL, MIN_H_0 } from "@/lib/layout/layout";
import { cn } from "@/lib/format/utils";
import { Spinner } from "@/components/ui/spinner";
import { useBrowser } from "@/lib/browser/browser-provider";
import { conversationLoginParameter } from "@/lib/browser/navigation/navigation";
import { useNavigation } from "@/lib/browser/navigation/navigation-provider";

export function AuthGuard({ children }: { children: ReactNode }) {
  const { status, reconnecting } = useAuth();
  const navigation = useNavigation();
  const browser = useBrowser();

  const isLoginPage = navigation.pathname() === "/login";

  // meiva:note
  // A redirect replaces the entry: the page the guard refused must not come back with the browser's
  // back button.
  useEffect(() => {
    if (status === "unauthenticated" && !isLoginPage) {
      const search = browser.navigation.location()?.search ?? "";
      const address = navigation.pathname() === "/"
        ? conversationLoginParameter(search) : null;
      navigation.replace(address === null ? "/login" : `/login?agent_id=${address}`);
    }
  }, [status, isLoginPage, navigation, browser]);

  // Show nothing while checking auth (avoids flash of unprotected content)
  if (status === "loading") {
    return (
      <div className={cn("items-center justify-center gap-3", FLEX_COL, FLEX_1, MIN_H_0)}>
        <Spinner className="size-6 text-primary" />
        {reconnecting && (
          <p className="text-sm text-muted-foreground" role="status">
            Reconnecting to host…
          </p>
        )}
      </div>
    );
  }

  // On login page, always show children (login form handles its own redirect)
  if (isLoginPage) return <>{children}</>;

  if (status === "authenticated") return <>{children}</>;

  // Unauthenticated + not login page — show nothing while redirecting.
  return null;
}
