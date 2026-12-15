import type { PendingAction } from "@/lib/agents/use-agents";
import type { useSidebarDirectory } from "./directory";
import type { InspectorActivitySection } from "@/lib/state/store";
import type { Harness } from "@/lib/harness/harness";
import type { AgentRow, AgentLineage, AgentUuid, ConversationAddress, LiveConversationLink } from "@/lib/contracts/types";

export interface Props {
  /** Server-driven agent list (TanStack Query cache, kept in sync by useAgents via SSE). */
  agents: AgentRow[];
  liveAgents?: readonly LiveConversationLink[];
  ancestors?: AgentLineage[];
  onVisibility?: (id: number, visible: boolean) => void;
  /** Per-agent lifecycle pending state (mutation isPending → row spinner). */
  pendingActions: Record<number, PendingAction>;
  /** Number of SpawningRow placeholders to render (in-flight spawns awaiting AgentSpawned). */
  pendingSpawnCount: number;
  /** True while the initial agent list fetch is in flight (cold load — no cached data yet). */
  isLoading: boolean;
  /** imperative lifecycle actions — provided by the caller's useAgents hook */
  onSpawn: (opts: { machine?: string; model?: string; reasoning_effort?: string; harness?: Harness }) => void;
  onRestart: (id: number, message: string) => void;
  onFork: (id: number, prompt?: string) => void;
  onCompact: (id: number) => void;
  onOpenInspector: () => void;
  onInspectLiveActivity?: (agent: AgentUuid, section: InspectorActivitySection) => void;
}


// ── Inner props shared by desktop + mobile ──

export interface InnerProps {
  agents: AgentRow[];
  liveAgents?: readonly LiveConversationLink[];
  directory: ReturnType<typeof useSidebarDirectory>;
  ancestors?: AgentLineage[];
  activeId: ConversationAddress | null;
  onSelectLive?: (id: ConversationAddress) => void;
  onInspectLiveActivity?: (id: ConversationAddress, agent: AgentUuid, section: InspectorActivitySection) => void;
  onSelect: (agent: AgentRow) => void;
  onMarkUnread?: (agentUuid: string, agentId: number) => Promise<void>;
  onInspect?: (id: number, section: InspectorActivitySection) => void;
  onVisibility?: (id: number, visible: boolean) => void;
  onSpawn: (opts: { machine?: string; model?: string; reasoning_effort?: string; harness?: Harness }) => void;
  onRestart: (id: number, message: string) => void;
  onFork: (id: number, prompt?: string) => void;
  onCompact: (id: number) => void;
  pendingActions: Record<number, PendingAction>;
  pendingSpawnCount: number;
  isLoading: boolean;
  onRename: (id: number, label: string) => void;
  showHidden: boolean;
}


export interface DesktopProps extends InnerProps {
  collapsed: boolean;
  onToggleCollapsed: () => void;
  /** Opens the floating search overlay (search button in the header / rail). */
  onSearchOpen: () => void;
}

export interface MobileProps extends InnerProps {
  mobileOpen: boolean;
  onMobileClose: () => void;
  onSearchOpen: () => void;
}
