"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { useRef } from "react";

import { errMsg } from "../contracts/errors";
import { AGENTS_QUERY_KEY, AGENT_DETAIL_QUERY_KEY, AGENT_DIRECTORY_QUERY_KEY } from "../fold/agents";
import { useStore } from "../state/store";
import { useApi } from "../transport/transport-context";

export function useAgentVisibility() {
  const rowText = useTranslations("agentRow");
  const client = useApi();
  const queryClient = useQueryClient();
  const pendingVisibility = useRef(new Set<number>());
  return async function setAgentVisibility(id: number, visible: boolean) {
    if (pendingVisibility.current.has(id)) return;
    pendingVisibility.current.add(id);
    const showToast = useStore.getState().showToast;
    try {
      const result = await client.patchAgentVisibility(id, visible);
      if (!result.supported) {
        showToast(rowText("visibilityUnsupported"));
        return;
      }
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: AGENTS_QUERY_KEY }),
        queryClient.invalidateQueries({ queryKey: AGENT_DIRECTORY_QUERY_KEY }),
        queryClient.invalidateQueries({ queryKey: [...AGENT_DETAIL_QUERY_KEY, id] }),
      ]);
      if (!visible) {
        showToast(rowText("agentHidden", { id }), {
          label: rowText("undoHide"),
          run: () => void setAgentVisibility(id, true),
        });
      }
    } catch (error) {
      showToast(rowText("visibilityFailed", { error: errMsg(error) }));
    } finally {
      pendingVisibility.current.delete(id);
    }
  };
}
