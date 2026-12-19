"use client";

import type { AgentUuid, ChatQuote, CommandItem, InboxDelivery } from "@/lib/contracts/types";
import type { HostAttachmentUpload } from "@/lib/transport/host/live";

import { useQuery } from "@tanstack/react-query";
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";

import {
  ComposerAttachmentStrip,
  ComposerMetaRow,
  handleComposerKeyDown,
} from "@/components/conversation/composer-helpers";
import {
  draftKey,
  quoteKey,
  readQuote,
  isAttempt,
  readSession,
  removeSession,
  resolveSendAttempt,
  writeSession,
  type SendAttempt,
} from "@/components/conversation/composer-session";
import {
  useComposerUploads,
  type StageQueueBatch,
} from "@/components/conversation/composer-uploads";
import {
  parseSlash,
  SlashAutocomplete,
  type SlashAutocompleteHandle,
} from "@/components/conversation/slash-autocomplete";
import { QuotePreview } from "./quote-preview";
import { SendButton } from "@/components/ui/send-button";
import { Textarea } from "@/components/ui/textarea";
import { useDeployState } from "@/lib/transport/deploy-state";
import { newOperationKey } from "@/lib/transport/operation-key";
import type { HostCommandCatalog } from "@/lib/transport/transport-context";
import type { Diagnostics } from "@/lib/transport/transport";
import { errMsg } from "@/lib/contracts/errors";
import { useBrowser } from "@/lib/browser/browser-provider";
import { cn } from "@/lib/format/utils";
import { useCoarsePointer } from "@/lib/input/use-coarse-pointer";
import {
  FLEX,
  FLEX_1,
  FLEX_COL,
  MIN_W_0,
} from "@/lib/layout/layout";

// meiva:note
// The composer's own bottom band: a 1px rule, 12px (`pt-3`), the control row,
// 24px (`pb-6`) of viewport clearance (user ruling 2026-10-31) — 73px at rest.
// The control row's minimum is the composer's own 36px controls (the `size-9`
// upload button and the `min-h-9` textarea). The band belongs to the composer
// alone: the sidebar footer draws a rule of its own, and the two are never
// aligned by design (user ruling 2026-11-01).
// meiva:link ui/web/src/docs/frontend-components/home-shell-chrome/bottom-rules.md
const COMPOSER_BAND_CLASS = "border-t border-border pt-3 pb-6";
const COMPOSER_BAND_ROW_CLASS = "min-h-9";

const NO_COMMANDS: CommandItem[] = [];
// meiva:note
// `meiva.composer.delivery` is an ephemeral per-device selection (the last Steer / Queue
// choice), not a durable preference. Each storage read state is handled explicitly: `found`
// accepts a known choice, while `absent` (never chosen on this browser) and `unavailable` (no
// storage in this frame) use the product default `steer`.
// meiva:link ui/web/src/docs/frontend-state/frontend-state.md
const DELIVERY_KEY = "meiva.composer.delivery";

function readDelivery(browser: ReturnType<typeof useBrowser>): InboxDelivery {
  const stored = browser.local.read(DELIVERY_KEY);
  switch (stored.state) {
    case "found":
      return stored.value === "steer" || stored.value === "queue" ? stored.value : "steer";
    case "absent":
      return "steer";
    case "unavailable":
      return "steer";
  }
}

export type ComposerMode = "disabled" | "idle" | "busy";
export type { StageQueueBatch } from "@/components/conversation/composer-uploads";

interface Props {
  // meiva:note
  // Where a failed command-catalog fetch is reported: the page's sink, the same one a render
  // crash and a stream failure reach. The shell hands it in; a test hands in its own instead
  // of replacing the console.
  diagnostics: Diagnostics;
  mode: ComposerMode;
  canSend?: boolean;
  hostUploads?: HostAttachmentUpload;
  hostCommands?: HostCommandCatalog;
  emptyConversation?: boolean;
  children?: React.ReactNode;
  onSend: (content: string, fileIds: string[], clientMessageId: string, quote?: ChatQuote, delivery?: InboxDelivery) => Promise<boolean>;
  quoteSelection?: { quote: ChatQuote; revision: number } | null;
  quoteAddress?: AgentUuid;
  onStop: () => void;
  stageQueue?: StageQueueBatch | null;
  focusToken?: number;
  draftAddress?: AgentUuid;
  maxWidthCss?: string;
  suggestions?: readonly string[] | null;
}

export function Composer({
  diagnostics,
  mode,
  canSend = true,
  hostUploads,
  hostCommands,
  emptyConversation = false,
  onSend,
  onStop,
  quoteSelection,
  quoteAddress,
  stageQueue = null,
  focusToken,
  draftAddress,
  maxWidthCss,
  suggestions = null,
  children,
}: Props) {
  const browser = useBrowser();
  const session = browser.session;
  const objectUrls = browser.objectUrls;
  const draftId = draftAddress;
  const [delivery, setDelivery] = useState<InboxDelivery>(() => readDelivery(browser));
  const [value, setValue] = useState(() => {
    if (draftId === undefined) return "";
    return readSession(session, draftKey(draftId)) ?? "";
  });
  const deploy = useDeployState();
  useLayoutEffect(() => () => deploy?.setDraft("empty"), [deploy]);
  const quoteId = quoteAddress;
  const [quote, setQuote] = useState<ChatQuote | null>(() => quoteId === undefined ? null : readQuote(session, quoteId));
  const quoteRef = useRef(quote);
  useEffect(() => { quoteRef.current = quote; }, [quote]);
  const [replySelection, setReplySelection] = useState<{
    options: readonly string[];
    index: number;
    consumed: boolean;
  } | null>(null);
  const currentReplySelection =
    replySelection !== null && replySelection.options === suggestions ? replySelection : null;
  const replyIndex = currentReplySelection?.index ?? 0;
  const [caret, setCaret] = useState(() => value.length);
  const [dragOver, setDragOver] = useState(false);
  const [sending, setSending] = useState(false);
  const sendingRef = useRef(false);
  const sendAttemptRef = useRef<SendAttempt | null>(null);
  // meiva:note
  // The in-flight lock gates submission and attachments — never the textarea's
  // readOnly/disabled state: on Android that tears down the IME connection and
  // the next voice/paste commit is lost silently.
  // meiva:link ui/web/src/docs/frontend-components/frontend-components.md
  const composerLocked = sending;

  const {
    attachments,
    readyFileIds,
    hasPendingStage,
    stageFiles,
    removeAttachment,
    retryAttachment,
    clearSubmittedAttachments,
  } = useComposerUploads({
    objectUrls,
    composerLocked,
    sendingRef,
    stageQueue,
    hostUploads,
  });

  const { data: commandCatalog = NO_COMMANDS } = useQuery({
    queryKey: ["host-agent-commands", hostCommands?.key],
    enabled: hostCommands !== undefined,
    queryFn: async ({ signal }) => {
      try {
        if (hostCommands === undefined) return NO_COMMANDS;
        return await hostCommands.load(signal);
      } catch (e) {
        diagnostics.warn(`[composer] getCommands failed: ${errMsg(e)}`);
        throw new Error("command catalog unavailable", { cause: e });
      }
    },
    staleTime: Infinity,
    retry: false,
  });
  const commands = hostCommands !== undefined ? commandCatalog : NO_COMMANDS;
  const taRef = useRef<HTMLTextAreaElement>(null);
  const consumedQuoteRevision = useRef<number | null>(null);
  useEffect(() => {
    if (!quoteSelection || quoteSelection.revision === consumedQuoteRevision.current || quoteSelection.quote.source_agent_id !== quoteId) return;
    consumedQuoteRevision.current = quoteSelection.revision;
    const selected = quoteSelection.quote;
    setQuote(selected);
    writeSession(session, quoteKey(quoteSelection.quote.source_agent_id), JSON.stringify(selected));
    taRef.current?.focus({ preventScroll: true });
  }, [quoteSelection, quoteId, session]);
  const clearQuote = () => {
    setQuote(null);
    if (quoteId !== undefined) removeSession(session, quoteKey(quoteId));
  };
  const chooseDelivery = (next: InboxDelivery) => {
    setDelivery(next);
    browser.local.write(DELIVERY_KEY, next);
  };
  const acRef = useRef<SlashAutocompleteHandle>(null);
  const pendingCaret = useRef<number | null>(null);
  const syncCaret = (ta: HTMLTextAreaElement) => setCaret(ta.selectionStart);

  const query = parseSlash(value, caret)?.query ?? null;

  const commandHint = useMemo(() => {
    const hintOf = (token: string) => {
      const hint = commands.find((c) => c.name === token.slice(1))?.instruction_hint;
      if (!hint) return null;
      return hint;
    };
    if (parseSlash(value, caret)) return null;
    const firstToken = /\S+/.exec(value);
    if (firstToken && firstToken[0].startsWith("/") && firstToken.index < caret) {
      return hintOf(firstToken[0]);
    }
    return null;
  }, [value, caret, commands]);

  useEffect(() => {
    if (focusToken === undefined) return;
    taRef.current?.focus();
  }, [focusToken]);

  useEffect(() => {
    const pos = pendingCaret.current;
    if (pos === null) return;
    pendingCaret.current = null;
    const ta = taRef.current;
    if (!ta) return;
    ta.focus();
    ta.setSelectionRange(pos, pos);
  }, [value, caret]);

  const hasAttachments = attachments.length > 0;
  useLayoutEffect(() => {
    const hasText = Boolean(value.trim());
    const saved = hasText && draftId !== undefined && writeSession(session, draftKey(draftId), value);
    if (!hasText && draftId !== undefined) removeSession(session, draftKey(draftId));
    deploy?.setDraft(hasAttachments ? "attachments" : !hasText ? "empty" : saved ? "saved" : "unsaved");
  }, [deploy, hasAttachments, value, draftId, session]);

  const send = async (content: string, fileIds: string[]) => {
    if (sendingRef.current) return;
    sendingRef.current = true;
    setSending(true);
    const sendingQuote = quote;
    try {
      const attempt = resolveSendAttempt(
        sendAttemptRef.current,
        content,
        fileIds,
        fileIds.length === 0 ? () => `web-send:${newOperationKey()}` : newOperationKey,
        sendingQuote ?? undefined,
      );
      sendAttemptRef.current = attempt;
      const ok = await onSend(content, fileIds, attempt.clientMessageId, attempt.quote, delivery);
      if (!ok) return;
      if (suggestions) {
        setReplySelection({ options: suggestions, index: replyIndex, consumed: true });
      }
      setValue((current) => (current.trim() === content ? "" : current));
      if (quoteRef.current === sendingQuote) setQuote(null);
      setCaret(0);
      clearSubmittedAttachments();
      if (quoteId !== undefined && sendingQuote && JSON.stringify(readQuote(session, quoteId)) === JSON.stringify(sendingQuote)) {
        removeSession(session, quoteKey(quoteId));
      }
      if (isAttempt(sendAttemptRef.current, attempt.clientMessageId)) {
        sendAttemptRef.current = null;
      }
    } finally {
      sendingRef.current = false;
      setSending(false);
    }
  };

  const submit = () => {
    if (!canSend || composerLocked || hasPendingStage) return;
    const content = value.trim();
    if (quote && !content) return;
    if (!content && readyFileIds.length === 0) return;
    void send(content, readyFileIds);
  };

  const runCommand = (cmd: CommandItem) => {
    if (composerLocked) return;
    const token = parseSlash(value, caret);
    if (!token) return;
    const head = `${value.slice(0, token.start)}/${cmd.name}`;
    const tail = value.slice(token.end);
    const pos = head.length + 1;
    pendingCaret.current = pos;
    setCaret(pos);
    setValue(`${head}${/^\s/.test(tail) ? "" : " "}${tail}`);
  };

  const offeredSuggestion =
    value === "" && !currentReplySelection?.consumed && suggestions?.length
      ? suggestions[replyIndex]
      : null;
  const suggestionPlaceholder =
    offeredSuggestion !== null && suggestions && suggestions.length > 1
      ? `[${replyIndex + 1}/${suggestions.length}] ${offeredSuggestion}`
      : offeredSuggestion;
  const acceptSuggestion = (text: string) => {
    pendingCaret.current = text.length;
    setCaret(text.length);
    setValue(text);
  };

  const canReceiveFiles = hostUploads !== undefined && canSend && !composerLocked && mode !== "disabled";
  const handleDrop = (e: React.DragEvent) => {
    if (!canReceiveFiles) return;
    e.preventDefault();
    setDragOver(false);
    const files = Array.from(e.dataTransfer.files);
    if (files.length > 0) stageFiles(files);
  };
  const handleDragOver = (e: React.DragEvent) => {
    if (!canReceiveFiles || !e.dataTransfer.types.includes("Files")) return;
    e.preventDefault();
    setDragOver(true);
  };
  const handlePaste = (e: React.ClipboardEvent<HTMLTextAreaElement>) => {
    if (!canReceiveFiles) return;
    const files = Array.from(e.clipboardData.files);
    if (files.length > 0) {
      e.preventDefault();
      stageFiles(files);
    }
  };

  const trimmed = value.trim();
  const hasContent = !!trimmed || (!quote && readyFileIds.length > 0);
  const coarsePointer = useCoarsePointer();
  const showStop = mode === "busy" && (!canSend || !hasContent) && !composerLocked;
  const buttonDisabled =
    composerLocked ||
    mode === "disabled" ||
    (!showStop && (!canSend || hasPendingStage || !hasContent));

  return (
    <div
      data-viewport-composer=""
      data-testid="composer"
      onDrop={handleDrop}
      onDragOver={handleDragOver}
      onDragLeave={() => setDragOver(false)}
      style={maxWidthCss ? { maxWidth: maxWidthCss } : undefined}
      // meiva:note
      // pt-0.5 is this side's share of the gap between the message list and the
      // band's rule; the timeline supplies the rest (its pb-1, 6px together).
      // The 2026-10-29 ruling set 10px; the user read that line as too airy the
      // same day. Everything below the rule is the band, and
      // the band is content-sized: it grows upward with the draft, so its rule
      // moves. No other column follows it: the sidebar footer's rule is its
      // own and never aligned with this one (user rulings 2026-10-29, 2026-11-01).
      // meiva:link ui/web/src/docs/frontend-components/home-shell-chrome/home-shell-chrome.md
      className={cn(
        "pointer-events-auto mx-auto w-full bg-background px-4 pt-0.5 transition-colors",
        MIN_W_0,
      )}
    >
      <div
        data-testid="composer-band"
        className={cn(
          "gap-2",
          COMPOSER_BAND_CLASS,
          FLEX,
          FLEX_COL,
          dragOver && "bg-primary/5 ring-1 ring-inset ring-primary/40",
        )}
      >
        {quote && (
          <div data-quote-exclude className="rounded border border-border bg-muted/40 px-3 py-2 text-sm" data-testid="composer-quote">
            <div className={cn(FLEX, "items-center justify-between gap-2 text-xs text-muted-foreground")}>
              <span>Quote · {quote.author}</span>
              <button type="button" aria-label="Remove quote" disabled={composerLocked} onClick={clearQuote}>×</button>
            </div>
            <QuotePreview text={quote.text} />
          </div>
        )}
        <ComposerMetaRow commandHint={commandHint} />
        <ComposerAttachmentStrip
          attachments={attachments}
          composerLocked={composerLocked}
          onRemove={removeAttachment}
          onRetry={retryAttachment}
        />
        <div className="relative">
          <SlashAutocomplete
            ref={acRef}
            commands={commands}
            query={query}
            onSelect={runCommand}
          />
          <div className={cn("gap-2 items-end", COMPOSER_BAND_ROW_CLASS, FLEX)}>
            {children}
            <Textarea
              ref={taRef}
              data-testid="composer-input"
              aria-label="Message your agent"
              aria-description={offeredSuggestion !== null ? "Up/Down to choose, Tab or Right Arrow to apply, then Enter to send." : undefined}
              autoComplete="off"
              data-form-type="other"
              data-1p-ignore
              data-lpignore="true"
              placeholder={
                suggestionPlaceholder ??
                (emptyConversation ? "Send the first message" : "Send a message")
              }
              value={value}
              onChange={(e) => {
                setValue(e.target.value);
                syncCaret(e.target);
              }}
              onKeyUp={(e) => syncCaret(e.currentTarget)}
              onClick={(e) => syncCaret(e.currentTarget)}
              onSelect={(e) => syncCaret(e.currentTarget)}
              onPaste={handlePaste}
              disabled={mode === "disabled" || !canSend}
              focusVisible={false}
              className={cn(
                "font-mono text-base md:text-base text-foreground placeholder:text-muted-foreground/60 resize-none max-h-[min(50vh,calc(var(--visual-viewport-height,100dvh)*0.45))] overflow-y-auto min-h-9 py-1.5 leading-5",
                FLEX_1,
              )}
              suppressHydrationWarning
              onKeyDown={(e) =>
                handleComposerKeyDown(e, {
                  ac: acRef.current,
                  offeredSuggestion,
                  composerLocked,
                  suggestions,
                  replyIndex,
                  mode,
                  coarsePointer,
                  acceptSuggestion,
                  onCycleSuggestion: (nextIndex) => {
                    if (!suggestions) return;
                    setReplySelection({
                      options: suggestions,
                      index: nextIndex,
                      consumed: false,
                    });
                  },
                  submit,
                })
              }
            />
            <div
              role="group"
              aria-label="Message delivery"
              className={cn(
                "shrink-0 items-center rounded-full border border-border bg-muted/40 p-0.5 text-[11px] leading-none",
                FLEX,
              )}
            >
              {(["steer", "queue"] as const).map((choice) => (
                <button
                  key={choice}
                  type="button"
                  aria-pressed={delivery === choice}
                  disabled={composerLocked || mode === "disabled" || !canSend}
                  title={choice === "steer"
                    ? "Send now and flush all pending messages together into the running turn"
                    : "Queue only; wait for the next steer or the turn's end"}
                  onClick={() => chooseDelivery(choice)}
                  className={cn(
                    "rounded-full px-2 py-1 transition disabled:opacity-40 disabled:cursor-not-allowed",
                    delivery === choice
                      ? "bg-background text-foreground shadow-sm"
                      : "text-muted-foreground hover:text-foreground",
                  )}
                >
                  {choice === "steer" ? "Steer" : "Queue"}
                </button>
              ))}
            </div>
            <SendButton
              data-testid="composer-send"
              state={sending ? "sending" : showStop ? "stop" : "send"}
              aria-label={sending ? "Sending" : showStop ? "Stop current turn" : "Send message"}
              disabled={buttonDisabled}
              onClick={() => {
                if (showStop) {
                  onStop();
                } else {
                  submit();
                }
              }}
            />
          </div>
        </div>
      </div>
    </div>
  );
}
