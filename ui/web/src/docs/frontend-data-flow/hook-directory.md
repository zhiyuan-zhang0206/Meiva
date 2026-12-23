# Hook directory

| hook | data |
|---|---|
| `useLiveChatView` (`lib/transport/transport-context.tsx`) | Live roster and the selected conversation's view and actions, provided by `app/live-conversation/index.tsx` |
| `useConversationSelection` (`lib/agents/use-conversation-selection.ts`) | Selected conversation from the address, session history and remembered selection (see [navigation history](../frontend-state/navigation-history.md)) |
| `useLiveStream` (`app/live-conversation/use-live-stream.ts`) | Selected conversation's event stream and live drafts (see [data flow](frontend-data-flow.md)) |
| `useStatsDashboard` (`lib/agents/sidebar-stats.ts`) | Footer Status chart, from `client.nodeStatus.usage` |
| `useSidebarOpen` (`lib/layout/sidebar-open.ts`) | Whether the left sidebar rail is open on desktop, kept in browser local storage |
| `useContextPanelOpen` (`lib/context/context-panel-open.ts`) | Whether the Inspector panel is open, kept in browser local storage |
| `useStreamReveal` (`lib/timeline/reveal/use-stream-reveal.ts`) | What a streaming row displays, decoupled from what has arrived (see [stream reveal](../frontend-components/timeline-view/stream-reveal.md)) |
| `useStreamEdgeFade` (`lib/timeline/reveal/use-stream-edge-fade.ts`) | Soft leading edge on revealed text (CSS Custom Highlight API; absent API or reduced motion → plain reveal) |
| `useDocumentViewing` (`lib/layout/use-document-viewing.ts`) | Page visibility and focus, the one viewing rule gating automatic read-state updates |
| `useMediaQuery` / `useBreakpoint` (`lib/layout/`) | Responsive breakpoints |
| `useTimeFormat` (`lib/format/use-time-format.ts`) | Shared timestamp formatting |
