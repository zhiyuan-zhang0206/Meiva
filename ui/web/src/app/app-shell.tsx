"use client";

import { useState, type ReactNode } from "react";

import { AuthGuard } from "@/components/auth/auth-guard";
import { Providers } from "@/components/shell/providers";
import { VisualViewportHeightSync } from "@/components/shell/visual-viewport-height-sync";
import { MessagesProvider } from "@/i18n/messages-provider";
import { BrowserProvider } from "@/lib/browser/browser-provider";
import { browser } from "@/lib/browser/system-browser";
import { useNavigation } from "@/lib/browser/navigation/navigation-provider";
import { SystemNavigationProvider } from "@/lib/browser/navigation/system-navigation";
import { SYSTEM_THEME } from "@/lib/layout/system-theme";
import { adaptFrozenTimelinePage } from "@/lib/timeline/frozen-chat";
import { createFrozenChatApi } from "@/lib/transport/frozen-chat/api";
import { notifySessionInvalid } from "@/lib/transport/sse-lifecycle";
import { browserSendJournal, systemHttpTransport } from "@/lib/transport/system-transport";

import { SettingsModalHost } from "./control/settings-modal";
import { LiveChat } from "./live-conversation";

interface AppShellProps {
  readonly children: ReactNode;
  readonly nonce?: string;
  readonly frozenChat?: boolean;
}

export function AppShell(props: AppShellProps) {
  return (
    <SystemNavigationProvider>
      <SelectedShell {...props} />
    </SystemNavigationProvider>
  );
}

function SelectedShell({ children, nonce, frozenChat = false }: AppShellProps) {
  const navigation = useNavigation();
  const [nodeApi] = useState(() => frozenChat
    ? createFrozenChatApi(systemHttpTransport(), adaptFrozenTimelinePage, notifySessionInvalid, false, () => {
      const href = browser.navigation.location()?.href;
      return href === undefined ? "" : new URL(href).origin;
    })
    : undefined);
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
    <Providers nonce={nonce} theme={SYSTEM_THEME} navigation={navigation} client={nodeApi} frozenChat={frozenChat}>
      <VisualViewportHeightSync />
      <AuthGuard>
        {nodeApi && navigation.pathname() === "/" ? (
          <LiveChat client={nodeApi.liveChat} getJournal={browserSendJournal}>{children}</LiveChat>
        ) : children}
        <SettingsModalHost />
      </AuthGuard>
    </Providers>
  );
}
