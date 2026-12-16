"use client";

import { createContext, useContext, type ReactNode } from "react";

import type { AgentInspectStatistics, CommandItem, AgentStepsSnapshot, AgentUuid, AnswerQuestions, BackendTimelineItem, ChatQuote, ConversationAddress, LiveAgentStatus, LiveChatViewChange, QuestionDisplay, PendingChatMessage, LiveConversationLink, LiveInspectorMetadata, LiveWorkspaceDocument, LiveWorkspaceDocumentKind } from "../contracts/types";

import type { HostAttachmentUpload, HostWorkspace } from "./frozen-chat/live";
import type { Api } from "./gateway/api-factory";
import type { StreamHub } from "./stream/stream-hub";

const ApiContext = createContext<Api | null>(null);
const FrozenChatContext = createContext(false);
const StreamHubContext = createContext<StreamHub | null>(null);
const WallClockContext = createContext<(() => number) | null>(null);

export function ApiProvider({ api, children, frozenChat = false }: { api: Api; children?: ReactNode; frozenChat?: boolean }) {
  return <ApiContext.Provider value={api}>
    <FrozenChatContext.Provider value={frozenChat}>{children}</FrozenChatContext.Provider>
  </ApiContext.Provider>;
}

export function useFrozenChat(): boolean {
  return useContext(FrozenChatContext);
}

// meiva:note
// The one way a component or hook reaches the gateway: the transport is a value the page
// hands down through <ApiProvider>, so a test renders the same provider with a fake and
// nothing replaces the transport module. There is no fallback to the app's own client:
// a missing provider is a composition error, and it says so.
export function useApi(): Api {
  const api = useContext(ApiContext);
  if (api === null) throw new Error("useApi must be used inside <ApiProvider>");
  return api;
}

export function StreamHubProvider({ hub, children }: { hub: StreamHub; children: ReactNode }) {
  return <StreamHubContext.Provider value={hub}>{children}</StreamHubContext.Provider>;
}

export function useStreamHub(): StreamHub {
  const hub = useContext(StreamHubContext);
  if (hub === null) throw new Error("useStreamHub must be used inside <StreamHubProvider>");
  return hub;
}

// meiva:note
// The wall clock the page reads, in epoch milliseconds: the root hands in the stream
// transport's `wallNow`, a test hands in the instant it wants.
export function WallClockProvider({ wallNow, children }: { wallNow: () => number; children: ReactNode }) {
  return <WallClockContext.Provider value={wallNow}>{children}</WallClockContext.Provider>;
}

export function useWallNow(): () => number {
  const wallNow = useContext(WallClockContext);
  if (wallNow === null) throw new Error("useWallNow must be used inside <WallClockProvider>");
  return wallNow;
}

export interface LiveWorkspaceFile {
  readonly path: string;
  readonly lineRange?: string;
  readonly sourceItemId?: string;
  readonly anchor?: string;
  readonly via?: readonly string[];
}

export interface HostCommandCatalog {
  readonly key: string;
  readonly load: (signal?: AbortSignal) => Promise<CommandItem[]>;
}

export interface LiveContinuationView {
  readonly address: ConversationAddress;
  readonly agent: AgentUuid;
  readonly generation: number;
  readonly label: string;
  readonly inspector?: LiveInspectorMetadata;
  readonly workspace?: HostWorkspace;
  readonly attachmentUploads?: HostAttachmentUpload;
  readonly hostCommands?: HostCommandCatalog;
  readonly readAttachment?: (id: string, signal: AbortSignal) => Promise<Blob>;
  readonly workspaceFile?: LiveWorkspaceFile;
  readonly workspaceTabs?: readonly LiveWorkspaceFile[];
  readonly closeWorkspaceTab?: (file: LiveWorkspaceFile) => void;
  readonly openWorkspaceFile?: (path: string | undefined, lineRange?: string, sourceItemId?: string, via?: readonly string[]) => void;
  readonly readDocument?: (kind: LiveWorkspaceDocumentKind, signal: AbortSignal) => Promise<LiveWorkspaceDocument>;
  readonly readActivity?: (hours: number | null, signal: AbortSignal) => Promise<AgentInspectStatistics>;
  readonly available: boolean;
  readonly loading: boolean;
  readonly items: readonly BackendTimelineItem[];
  readonly status: ReactNode;
  readonly hasActiveWork: boolean;
  readonly activeTurnStartedAt?: string | null;
  readonly pendingMessages?: readonly PendingChatMessage[];
  readonly serverClockOffsetMs?: number;
  readonly canSend: boolean;
  readonly canStop: boolean;
  readonly pendingQuestions?: readonly QuestionDisplay[];
  readonly questionsFailed?: boolean;
  readonly answerQuestions?: (
    body: AnswerQuestions, key: string,
  ) => Promise<{ kind: "settled" } | { kind: "changed"; open: QuestionDisplay[] }>;
  readonly replaceQuestions?: (open: QuestionDisplay[]) => void;
  readonly refreshQuestions?: () => Promise<void>;
  readonly steps?: AgentStepsSnapshot;
  readonly hasMoreOlder: boolean;
  readonly loadingOlder: boolean;
  readonly readerLoadingOlder: boolean;
  readonly loadOlder: (reader: boolean) => void;
  readonly submit: (content: string, files: string[], composerKey: string, quote?: ChatQuote) => Promise<boolean>;
  readonly stop: () => void;
  readonly onReadingTail?: (reading: boolean) => void;
  readonly unhide?: () => void;
  readonly suggestions?: readonly string[];
  readonly external?: {
    readonly harness: string;
    readonly host: string;
    readonly status: LiveAgentStatus;
    readonly clientName?: string | null;
  };
}

export interface LiveRosterState {
  readonly loading: boolean;
  readonly failure?: { readonly retry: () => void; readonly retrying: boolean };
}

interface LiveChatView extends LiveRosterState {
  readonly agents: readonly LiveConversationLink[];
  readonly continuation?: LiveContinuationView;
  readonly updateView?: (agent: AgentUuid, change: LiveChatViewChange) => Promise<void>;
}

const LiveChatViewContext = createContext<LiveChatView | null>(null);
export const LiveChatViewProvider = LiveChatViewContext.Provider;

export function useLiveChatView(): LiveChatView | null {
  return useContext(LiveChatViewContext);
}
