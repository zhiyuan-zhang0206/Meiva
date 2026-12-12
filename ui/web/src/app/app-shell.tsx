"use client";

import type { ReactNode } from "react";

import { AuthGuard } from "@/components/auth/auth-guard";
import { Providers } from "@/components/shell/providers";
import { VisualViewportHeightSync } from "@/components/shell/visual-viewport-height-sync";
import { MessagesProvider } from "@/i18n/messages-provider";
import { BrowserProvider } from "@/lib/browser/browser-provider";
import { browser } from "@/lib/browser/system-browser";
import { useNavigation } from "@/lib/browser/navigation/navigation-provider";
import { SystemNavigationProvider } from "@/lib/browser/navigation/system-navigation";
import { SYSTEM_THEME } from "@/lib/layout/system-theme";

import { SettingsModalHost } from "./control/settings-modal";

interface AppShellProps {
  readonly children: ReactNode;
  readonly nonce?: string;
}

export function AppShell(props: AppShellProps) {
  return (
    <SystemNavigationProvider>
      <SelectedShell {...props} />
    </SystemNavigationProvider>
  );
}

function SelectedShell({ children, nonce }: AppShellProps) {
  const navigation = useNavigation();
  if (navigation.pathname() === "/node") {
    return (
      <SYSTEM_THEME.Provider nonce={nonce}>
        <BrowserProvider browser={browser}>
          <MessagesProvider>
            <VisualViewportHeightSync />
            {children}
          </MessagesProvider>
        </BrowserProvider>
      </SYSTEM_THEME.Provider>
    );
  }
  return (
    <Providers nonce={nonce} theme={SYSTEM_THEME} navigation={navigation}>
      <VisualViewportHeightSync />
      <AuthGuard>
        {children}
        <SettingsModalHost />
      </AuthGuard>
    </Providers>
  );
}
