"use client";

// meiva:link base/agents/inbox/attention/README.md
import { useEffect, useRef, useState } from "react";

import { useBrowser } from "../browser/browser-provider";
import { ATTENTION_HEARTBEAT_MS } from "../contracts/constants-generated";
import { API_BASE } from "../transport/api-base";
import { useApi, useFrozenChat, useStreamHub, useWallNow } from "../transport/transport-context";
import type { PageHandle } from "../transport/transport";
import { attendedAgent, IDLE_CHECK_MS, INPUT_EVENTS, isIdle } from "./focus-plan";

export function FocusReporter({ presentedAgentId }: { presentedAgentId: number | null }) {
  const api = useApi();
  const frozenChat = useFrozenChat();
  const browser = useBrowser();
  const { page } = useStreamHub().transport;
  const [clientId] = useState(() => api.newOperationKey());
  const visible = usePageVisible(page);
  const idle = useIdle(page);
  const agentId = attendedAgent({ agentOnPage: presentedAgentId, visible, idle });
  const open = useRef<number | null>(null);

  useEffect(() => {
    if (agentId === null && open.current === null) return;
    open.current = agentId;
    const post = () => {
      api.recordAttentionFocus({ client_id: clientId, agent_id: agentId }).catch(() => undefined);
    };
    post();
    if (agentId === null) return;
    const heartbeat = setInterval(post, ATTENTION_HEARTBEAT_MS);
    return () => clearInterval(heartbeat);
  }, [api, clientId, agentId]);

  useEffect(() => {
    const look = open;
    return () => {
      if (look.current === null) return;
      look.current = null;
      api.recordAttentionFocus({ client_id: clientId, agent_id: null }).catch(() => undefined);
    };
  }, [api, clientId]);

  useEffect(() => {
    const endByBeacon = () => {
      if (open.current === null) return;
      open.current = null;
      if (frozenChat) {
        api.recordAttentionFocus({ client_id: clientId, agent_id: null }, { keepalive: true }).catch(() => undefined);
        return;
      }
      browser.beacon.send(
        `${API_BASE}/api/attention/focus`,
        JSON.stringify({ client_id: clientId, agent_id: null }),
      );
    };
    const onVisibility = () => {
      if (page.visibilityState !== "visible") endByBeacon();
    };
    page.addEventListener("visibilitychange", onVisibility);
    page.defaultView?.addEventListener("pagehide", endByBeacon);
    return () => {
      page.removeEventListener("visibilitychange", onVisibility);
      page.defaultView?.removeEventListener("pagehide", endByBeacon);
    };
  }, [api, browser, clientId, frozenChat, page]);

  return null;
}

function usePageVisible(page: PageHandle): boolean {
  const [visible, setVisible] = useState(() => page.visibilityState === "visible");
  useEffect(() => {
    const sync = () => setVisible(page.visibilityState === "visible");
    page.addEventListener("visibilitychange", sync);
    sync();
    return () => page.removeEventListener("visibilitychange", sync);
  }, [page]);
  return visible;
}

function useIdle(page: PageHandle): boolean {
  const wallNow = useWallNow();
  const [idle, setIdle] = useState(false);
  useEffect(() => {
    const view = page.defaultView;
    if (view === null) return;
    let presence = { lastInputAt: wallNow(), blurred: false };
    const active = () => {
      presence = { lastInputAt: wallNow(), blurred: false };
      setIdle(false);
    };
    const blur = () => {
      presence = { ...presence, blurred: true };
      setIdle(true);
    };
    const check = setInterval(() => setIdle(isIdle(presence, wallNow())), IDLE_CHECK_MS);
    for (const type of INPUT_EVENTS) view.addEventListener(type, active, { passive: true });
    view.addEventListener("focus", active);
    view.addEventListener("blur", blur);
    return () => {
      clearInterval(check);
      for (const type of INPUT_EVENTS) view.removeEventListener(type, active);
      view.removeEventListener("focus", active);
      view.removeEventListener("blur", blur);
    };
  }, [page, wallNow]);
  return idle;
}
