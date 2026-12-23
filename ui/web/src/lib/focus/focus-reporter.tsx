"use client";

// meiva:link meiva_meta_harness/domain/inbox/attention/README.md
import { useEffect, useRef, useState } from "react";

import { ATTENTION_HEARTBEAT_MS } from "../contracts/constants-generated";
import type { AgentUuid } from "../contracts/types";
import { newOperationKey } from "../transport/operation-key";
import { useApi, usePage, useWallNow } from "../transport/transport-context";
import type { PageHandle } from "../transport/transport";
import { usePageVisible } from "../transport/page-visible";
import { attendedAgent, IDLE_CHECK_MS, INPUT_EVENTS, isIdle } from "./focus-plan";

export function FocusReporter({ presentedAgentUuid }: { presentedAgentUuid: AgentUuid | null }) {
  const api = useApi();
  const { page } = usePage();
  const [clientId] = useState(() => newOperationKey());
  const visible = usePageVisible(page);
  const idle = useIdle(page);
  const agentUuid = attendedAgent({ agentOnPage: presentedAgentUuid, visible, idle });
  const open = useRef<AgentUuid | null>(null);

  useEffect(() => {
    if (agentUuid === null && open.current === null) return;
    open.current = agentUuid;
    const post = () => {
      api.recordAttentionFocus({ client_id: clientId, agent_uuid: agentUuid }).catch(() => undefined);
    };
    post();
    if (agentUuid === null) return;
    const heartbeat = setInterval(post, ATTENTION_HEARTBEAT_MS);
    return () => clearInterval(heartbeat);
  }, [api, clientId, agentUuid]);

  useEffect(() => {
    const look = open;
    return () => {
      if (look.current === null) return;
      look.current = null;
      api.recordAttentionFocus({ client_id: clientId, agent_uuid: null }).catch(() => undefined);
    };
  }, [api, clientId]);

  useEffect(() => {
    const endByBeacon = () => {
      if (open.current === null) return;
      open.current = null;
      api.recordAttentionFocus({ client_id: clientId, agent_uuid: null }, { keepalive: true }).catch(() => undefined);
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
  }, [api, clientId, page]);

  return null;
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
