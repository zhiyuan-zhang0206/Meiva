"use client";

import { createContext, useContext, type ReactNode } from "react";

import type { AgentInspectStatistics, CommandItem, AgentStepsSnapshot, AgentUuid, AnswerQuestions, BackendTimelineItem, ChatQuote, ConversationAddress, ForkResultWire, LiveChatViewChange, QuestionDisplay, PendingChatMessage, LiveConversationLink, LiveInspectorMetadata, LiveWorkspaceDocument, LiveWorkspaceDocumentKind, SentFile } from "../contracts/types";

import type { Api } from "./host/api";
import type { HostAttachmentUpload, HostWorkspace } from "./host/live";
import type { PagePort } from "./transport";

const ApiContext = createContext<Api | null>(null);
const PageContext = createContext<PagePort | null>(null);
const WallClockContext = createContext<(() => number) | null>(null);

export function ApiProvider({ api, children }: { api: Api; children?: ReactNode }) {
  return <ApiContext.Provider value={api}>{children}</ApiContext.Provider>;
}

// meiva:note
// The one way a component or hook reaches the host: the transport is a value the page
// hands down through <ApiProvider>, so a test renders the same provider with a fake and
// nothing replaces the transport module. There is no fallback to the app's own client:
// a missing provider is a composition error, and it says so.
export function useApi(): Api {
  const api = useContext(ApiContext);
  if (api === null) throw new Error("useApi must be used inside <ApiProvider>");
  return api;
}

export function PageProvider({ page, children }: { page: PagePort; children: ReactNode }) {
  return <PageContext.Provider value={page}>{children}</PageContext.Provider>;
}

export function usePage(): PagePort {
  const page = useContext(PageContext);
  if (page === null) throw new Error("usePage must be used inside <PageProvider>");
  return page;
}

// meiva:note
// The wall clock the page reads, in epoch milliseconds: the root hands in the system
// clock, a test hands in the instant it wants.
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
  readonly kind?: "dir";
}

export interface HostCommandCatalog {
  readonly key: string;
  readonly load: (signal?: AbortSignal) => Promise<CommandItem[]>;
}

export interface QuestionSubmitFeedback {
  readonly changed: boolean;
  readonly error: string | null;
  readonly retry?: { readonly intent: string; readonly key: string };
}

export function questionBatchIntent(agentId: string | number, body: AnswerQuestions): string {
  return JSON.stringify({ agentId, body });
}

export interface LiveContinuationView {
  readonly address: ConversationAddress;
  readonly agent: AgentUuid;
  readonly label: string;
  readonly inspector?: LiveInspectorMetadata;
  readonly workspace?: HostWorkspace;
  readonly attachmentUploads?: HostAttachmentUpload;
  readonly hostCommands?: HostCommandCatalog;
  readonly readAttachment?: (id: string, signal: AbortSignal) => Promise<Blob>;
  readonly workspaceFile?: LiveWorkspaceFile;
  readonly workspaceTabs?: readonly LiveWorkspaceFile[];
  readonly closeWorkspaceTab?: (file: LiveWorkspaceFile) => void;
  readonly openWorkspaceFile?: (
    path: string | undefined,
    lineRange?: string,
    sourceItemId?: string,
    via?: readonly string[],
    kind?: "dir",
  ) => void;
  readonly readDocument?: (kind: LiveWorkspaceDocumentKind, signal: AbortSignal) => Promise<LiveWorkspaceDocument>;
  readonly readActivity?: (hours: number | null, signal: AbortSignal) => Promise<AgentInspectStatistics>;
  readonly available: boolean;
  readonly loading: boolean;
  // Set when the conversation could not be read at all, after the automatic retries.
  readonly loadFailure?: { readonly retry: () => void };
  readonly revalidating?: boolean;
  readonly items: readonly BackendTimelineItem[];
  readonly hasActiveWork: boolean;
  readonly attachedRunning?: boolean;
  readonly activeTurnStartedAt?: string | null;
  readonly pendingMessages?: readonly PendingChatMessage[];
  readonly serverClockOffsetMs?: number;
  readonly canSend: boolean;
  readonly canStop: boolean;
  readonly pendingQuestions?: readonly QuestionDisplay[];
  readonly questionFeedback?: QuestionSubmitFeedback;
  readonly inFlightQuestionIds?: readonly number[];
  readonly answerQuestions?: (
    body: AnswerQuestions, key: string,
  ) => Promise<{ kind: "settled" } | { kind: "changed"; open: QuestionDisplay[] }>;
  readonly applyQuestions?: (open: QuestionDisplay[]) => void;
  readonly refreshQuestions?: () => Promise<void>;
  readonly steps?: AgentStepsSnapshot;
  readonly hasMoreOlder: boolean;
  readonly loadingOlder: boolean;
  readonly readerLoadingOlder: boolean;
  readonly loadOlder: (reader: boolean) => void;
  readonly submit: (content: string, files: readonly SentFile[], clientMessageId: string, quote?: ChatQuote) => Promise<boolean>;
  readonly stop: () => void;
  readonly onReadingTail?: (reading: boolean) => void;
  readonly unhide?: () => void;
  readonly suggestions?: readonly string[];
}

export interface LiveRosterState {
  readonly unavailableHosts?: readonly string[];
  readonly loading: boolean;
  readonly failure?: { readonly retry: () => void; readonly retrying: boolean };
}

interface LiveChatView extends LiveRosterState {
  readonly agents: readonly LiveConversationLink[];
  readonly continuation?: LiveContinuationView;
  readonly updateView?: (agent: AgentUuid, change: LiveChatViewChange) => Promise<void>;
  readonly setLabel?: (agent: AgentUuid, label: string) => Promise<void>;
  readonly nest?: (agent: AgentUuid, nestedUnder: AgentUuid | null) => Promise<void>;
  readonly fork?: (agent: AgentUuid, options: { label: string; prompt?: string }) => Promise<ForkResultWire>;
  readonly beginReading?: (agent: AgentUuid | null) => void;
  /** The release each Host that answered the list runs. */
  readonly releases?: Readonly<Record<string, string | null>>;
}

const LiveChatViewContext = createContext<LiveChatView | null>(null);
export const LiveChatViewProvider = LiveChatViewContext.Provider;

export function useLiveChatView(): LiveChatView | null {
  return useContext(LiveChatViewContext);
}
