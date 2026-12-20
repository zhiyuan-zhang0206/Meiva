"use client";

import { useCallback, useEffect, useState, type ReactNode } from "react";

import { AuthGuard } from "@/components/auth/auth-guard";
import { DeployBanner } from "@/components/shell/deploy-banner";
import { Providers } from "@/components/shell/providers";
import { VisualViewportHeightSync } from "@/components/shell/visual-viewport-height-sync";
import { browser, reloadPage, watchNextAssetFailures } from "@/lib/browser/system-browser";
import { useNavigation } from "@/lib/browser/navigation/navigation-provider";
import { SystemNavigationProvider } from "@/lib/browser/navigation/system-navigation";
import { SYSTEM_THEME } from "@/lib/layout/system-theme";
import { createDeployState, DeployStateContext, RELEASE_HEADER } from "@/lib/transport/deploy-state";
import { createHostApi } from "@/lib/transport/host/api";
import { notifySessionInvalid } from "@/lib/auth/auth-context";
import { systemAttachmentDigest, systemHttpTransport } from "@/lib/transport/system-transport";

import { SettingsModalHost } from "./control/settings-modal";
import { LiveChat } from "./live-conversation";

interface AppShellProps {
  readonly children: ReactNode;
  readonly nonce?: string;
  readonly release: string | null;
}

export function AppShell(props: AppShellProps) {
  return (
    <SystemNavigationProvider>
      <SelectedShell {...props} />
    </SystemNavigationProvider>
  );
}

function SelectedShell({ children, nonce, release }: AppShellProps) {
  const navigation = useNavigation();
  const [state] = useState(() => createDeployState(release));
  const [attachmentDigest] = useState(systemAttachmentDigest);
  const [http] = useState(systemHttpTransport);
  const [nodeApi] = useState(() => createHostApi(http, notifySessionInvalid, () => {
    const href = browser.navigation.location()?.href;
    return href === undefined ? "" : new URL(href).origin;
  }, state));
  useEffect(() => watchNextAssetFailures(state.failedAsset), [state]);
  const webRelease = useCallback(async (signal: AbortSignal) => {
    const response = await http.fetch("/", { method: "HEAD", cache: "no-store", signal });
    if (!response.ok) throw new Error("The Web page is unavailable.");
    return response.headers.get(RELEASE_HEADER);
  }, [http]);
  return (
    <DeployStateContext.Provider value={state}>
      <Providers nonce={nonce} theme={SYSTEM_THEME} navigation={navigation} client={nodeApi}
        banner={<DeployBanner state={state} reconnect={nodeApi.checkAuth} webRelease={webRelease} reload={reloadPage} />}>
        <VisualViewportHeightSync />
        <AuthGuard>
          {navigation.pathname() === "/" ? (
            <LiveChat client={nodeApi.liveChat} attachmentDigest={attachmentDigest}>{children}</LiveChat>
          ) : children}
          <SettingsModalHost />
        </AuthGuard>
      </Providers>
    </DeployStateContext.Provider>
  );
}
