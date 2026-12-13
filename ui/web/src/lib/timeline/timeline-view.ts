import type { BackendTimelineItem, ConnectionState } from "../contracts/types";
import type { CompactTransitionBuffer } from "../layout/compact-transition";
import type { LiveCompact } from "./live-compact";

import type { OlderLoadOrigin } from "./timeline-plan";

export type { OlderLoadOrigin };

// meiva:link ui/web/src/docs/frontend-state/timeline-cache.md
export interface UseTimelineResult {
  items: BackendTimelineItem[];
  compactBuffer: CompactTransitionBuffer | null;
  liveCompact?: LiveCompact | null;
  streamingCode: boolean;
  connectionState: ConnectionState;
  turnActive: boolean;
  activeTurnStartedAt?: string | null;
  serverClockOffsetMs?: number;
  loadAround?: (seq: string) => void;
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/sticky-scroll.md
  isLoading: boolean;
  sourceReady: boolean;
  prewarming: boolean;
  historyUnmigrated?: boolean;
  frozenChatManifestSha256?: string;
  sourceFresh?: boolean;
  error: Error | null;
  isFetching: boolean;
  retryTimeline: () => void;
  hasMoreOlder: boolean;
  loadingOlder: boolean;
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/history-paging.md
  readerLoadingOlder: boolean;
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/history-paging.md
  loadOlder: (origin: OlderLoadOrigin) => void;
  cancelBackgroundOlderLoad: () => boolean;
}
