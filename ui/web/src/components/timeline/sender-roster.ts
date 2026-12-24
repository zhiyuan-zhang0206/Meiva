import { useMemo } from "react";

import type { SenderRoster } from "@/lib/format/inbound-source";
import { useLiveChatView } from "@/lib/transport/transport-context";

/** The fleet's Agents by id, for naming the sender of a message; none until the roster loads. */
export function useSenderRoster(): SenderRoster | undefined {
  const roster = useLiveChatView()?.agents;
  return useMemo(() => roster && new Map(roster.map((agent) => [agent.agent, agent])), [roster]);
}
