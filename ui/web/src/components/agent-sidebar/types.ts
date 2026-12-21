import type { InspectorActivitySection } from "@/lib/state/store";
import type { AgentUuid, ConversationAddress, LiveConversationLink } from "@/lib/contracts/types";

export interface Props {
  liveAgents?: readonly LiveConversationLink[];
  /** True while the initial live roster fetch is in flight (cold load — no cached data yet). */
  isLoading: boolean;
  onInspectLiveActivity?: (agent: AgentUuid, section: InspectorActivitySection) => void;
  /** Collapses the desktop sidebar rail. */
  onCollapse?: () => void;
}


// ── Inner props shared by desktop + mobile ──

export interface InnerProps {
  liveAgents?: readonly LiveConversationLink[];
  activeId: ConversationAddress | null;
  onSelectLive: (id: ConversationAddress) => void;
  onInspectLiveActivity?: (id: ConversationAddress, agent: AgentUuid, section: InspectorActivitySection) => void;
  isLoading: boolean;
  showHidden: boolean;
}


export interface DesktopProps extends InnerProps {
  /** Opens the floating search overlay (search button in the header). */
  onSearchOpen: () => void;
  /** Opens the New Agent creation view. */
  onCreateOpen: () => void;
  /** Collapses the desktop sidebar rail. */
  onCollapse?: () => void;
}

export interface MobileProps extends InnerProps {
  mobileOpen: boolean;
  onMobileClose: () => void;
  onSearchOpen: () => void;
  onCreateOpen: () => void;
}
