"use client";

import type { LocalSendRequest } from "@/lib/composer/use-local-sends";
import type { Quote } from "@/lib/contracts/types";

import { useQuery } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { useEffect, useMemo, useRef, useState } from "react";

import {
  ComposerAttachmentStrip,
  ComposerHeldBatchBanner,
  ComposerMetaRow,
  handleComposerKeyDown,
} from "@/components/conversation/composer-helpers";
import {
  draftKey,
  quoteKey,
  readQuote,
  isAttempt,
  readSendAttempt,
  readSession,
  removeSession,
  resolveSendAttempt,
  sendAttemptKey,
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
import { SendButton } from "@/components/ui/send-button";
import { Textarea } from "@/components/ui/textarea";
import { MessageDeliveryUnknownError } from "@/lib/transport/api";
import { useApi, useWallNow } from "@/lib/transport/transport-context";
import type { Diagnostics } from "@/lib/transport/transport";
import { errMsg } from "@/lib/contracts/errors";
import { clearMessageSent, markMessageSent } from "@/lib/format/interaction-timing";
import { track } from "@/lib/telemetry/telemetry";
import type { CommandItem, DeliveredUploadStatus } from "@/lib/contracts/types";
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

import type { BrowserStorage } from "@/lib/browser/browser";

export function clearPersistedSend(
  session: BrowserStorage,
  agentId: number,
  clientMessageId: string,
  content: string,
  quote?: Quote,
): void {
  if (readSendAttempt(session, agentId)?.clientMessageId === clientMessageId) {
    removeSession(session, sendAttemptKey(agentId));
  }
  if (content && readSession(session, draftKey(agentId))?.trim() === content) {
    removeSession(session, draftKey(agentId));
  }
  if (quote && JSON.stringify(readQuote(session, agentId)) === JSON.stringify(quote)) {
    removeSession(session, quoteKey(agentId));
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
  children?: React.ReactNode;
  onSend: (content: string, fileIds: string[], clientMessageId: string, quote?: Quote) => Promise<boolean>;
  onLocalSend?: (request: LocalSendRequest) => Promise<boolean>;
  quoteSelection?: { quote: Quote; revision: number } | null;
  onStop: () => void;
  onUploadFiles?: (files: File[]) => void;
  stageQueue?: StageQueueBatch | null;
  onDeliveringBatchChange?: (batch: DeliveredUploadStatus | null) => void;
  onUploadError?: (msg: string) => void;
  filesUploading?: boolean;
  focusToken?: number;
  agentId?: number | null;
  agentTerminated?: boolean;
  maxWidthCss?: string;
  suggestions?: readonly string[] | null;
  suggestionOfferId?: number | null;
}

export function Composer({
  diagnostics,
  mode,
  onSend,
  onLocalSend,
  onStop,
  quoteSelection,
  onUploadFiles,
  stageQueue = null,
  onDeliveringBatchChange,
  onUploadError,
  filesUploading = false,
  focusToken,
  agentId = null,
  agentTerminated = false,
  maxWidthCss,
  suggestions = null,
  suggestionOfferId = null,
  children,
}: Props) {
  const client = useApi();
  const acceptedCandidate = useRef<{ agentId: number; offerId: number; index: number; text: string } | null>(null);
  const wallNow = useWallNow();
  const t = useTranslations("common");
  const browser = useBrowser();
  const session = browser.session;
  const objectUrls = browser.objectUrls;
  const prevAgentIdRef = useRef(agentId);
  const [value, setValue] = useState(() => {
    if (agentId == null) return "";
    return readSession(session, draftKey(agentId)) ?? "";
  });
  const [quote, setQuote] = useState<Quote | null>(() => agentId == null ? null : readQuote(session, agentId));
  const quoteRef = useRef(quote);
  useEffect(() => { quoteRef.current = quote; }, [quote]);
  const [replySelection, setReplySelection] = useState<{
    options: readonly string[];
    agentId: number | null;
    index: number;
    consumed: boolean;
  } | null>(null);
  const currentReplySelection =
    replySelection !== null && replySelection.options === suggestions && replySelection.agentId === agentId
      ? replySelection
      : null;
  const replyIndex = currentReplySelection?.index ?? 0;
  useEffect(() => { acceptedCandidate.current = null; }, [agentId]);
  const [caret, setCaret] = useState(() => value.length);
  const [dragOver, setDragOver] = useState(false);
  const [sending, setSending] = useState(false);
  const sendingRef = useRef(false);
  const [initialSendAttempt] = useState<SendAttempt | null>(() =>
    agentId == null ? null : readSendAttempt(session, agentId),
  );
  const sendAttemptRef = useRef<SendAttempt | null>(initialSendAttempt);
  // meiva:note
  // The in-flight lock gates submission and attachments — never the textarea's
  // readOnly/disabled state: on Android that tears down the IME connection and
  // the next voice/paste commit is lost silently.
  // meiva:link ui/web/src/docs/frontend-components/frontend-components.md
  const composerLocked = sending && !onLocalSend;

  const {
    attachments,
    readyFileIds,
    hasPendingStage,
    deliveryInFlight,
    heldBatch,
    stageFiles,
    removeAttachment,
    retryAttachment,
    clearSubmittedAttachments,
    recordBatchAccepted,
    restoreHeldBatch,
    retryHeldBatch,
  } = useComposerUploads({
    agentId,
    client,
    session,
    objectUrls,
    composerLocked,
    stageQueue,
    onUploadFiles,
    onDeliveringBatchChange,
    onUploadError,
  });

  const { data: commands = [] } = useQuery({
    queryKey: ["agent-commands", agentId],
    queryFn: async () => {
      try {
        return await (agentId == null ? client.getCommands() : client.getCommands(agentId));
      } catch (e) {
        diagnostics.warn(`[composer] getCommands failed: ${errMsg(e)}`);
        throw new Error("command catalog unavailable", { cause: e });
      }
    },
    staleTime: Infinity,
    retry: false,
  });
  const taRef = useRef<HTMLTextAreaElement>(null);
  const consumedQuoteRevision = useRef<number | null>(null);
  useEffect(() => {
    if (!quoteSelection || quoteSelection.revision === consumedQuoteRevision.current || quoteSelection.quote.source_agent_id !== agentId) return;
    consumedQuoteRevision.current = quoteSelection.revision;
    const selected = quoteSelection.quote;
    setQuote(selected);
    writeSession(session, quoteKey(quoteSelection.quote.source_agent_id), JSON.stringify(selected));
    taRef.current?.focus({ preventScroll: true });
  }, [quoteSelection, agentId, session]);
  const clearQuote = () => {
    setQuote(null);
    if (agentId != null) removeSession(session, quoteKey(agentId));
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

  const retainedDraftsRef = useRef(new Map<number, string>());
  const valueRef = useRef(value);
  useEffect(() => {
    valueRef.current = value;
  }, [value]);
  useEffect(() => {
    const prevId = prevAgentIdRef.current;
    if (prevId != null && prevId !== agentId) {
      const snapshot = valueRef.current;
      const trimmed = snapshot.trim();
      if (trimmed) {
        writeSession(session, draftKey(prevId), snapshot);
      } else if (!retainedDraftsRef.current.has(prevId)) {
        removeSession(session, draftKey(prevId));
      }
    }
    if (agentId != null && agentId !== prevId) {
      const draft = readSession(session, draftKey(agentId)) ?? "";
      setValue(draft);
      setQuote(readQuote(session, agentId));
      setCaret(draft.length);
      const attempt = readSendAttempt(session, agentId);
      sendAttemptRef.current = attempt;
    }
    prevAgentIdRef.current = agentId;
  }, [agentId, session]);

  useEffect(() => {
    if (agentId == null) return;
    const trimmed = value.trim();
    if (trimmed) {
      retainedDraftsRef.current.delete(agentId);
      writeSession(session, draftKey(agentId), value);
    } else if (!retainedDraftsRef.current.has(agentId)) {
      removeSession(session, draftKey(agentId));
    }
  }, [value, agentId, session]);

  const send = async (content: string, fileIds: string[]) => {
    const sendingAgentId = agentId;
    const optimistic = onLocalSend !== undefined && sendingAgentId !== null;
    if (!optimistic && sendingRef.current) return;
    if (!optimistic) {
      sendingRef.current = true;
      setSending(true);
    }
    const sendingQuote = quote;
    const accepted = acceptedCandidate.current;
    let activeAttempt: SendAttempt | null = null;
    try {
      const attempt = resolveSendAttempt(
        session,
        sendAttemptRef.current,
        sendingAgentId,
        content,
        fileIds,
        optimistic ? () => `web-send:${client.newOperationKey()}` : client.newOperationKey,
        sendingQuote ?? undefined,
        optimistic && sendAttemptRef.current === null,
      );
      activeAttempt = attempt;
      sendAttemptRef.current = attempt;
      let localDelivery: Promise<boolean> | undefined;
      if (sendingAgentId != null) {
        const sentAt = wallNow();
        if (optimistic) {
          const files = attachments.filter((entry) => entry.fileId !== null && fileIds.includes(entry.fileId));
          writeSession(session, sendAttemptKey(sendingAgentId), JSON.stringify(attempt));
          if (content) writeSession(session, draftKey(sendingAgentId), content);
          if (sendingQuote) writeSession(session, quoteKey(sendingAgentId), JSON.stringify(sendingQuote));
          retainedDraftsRef.current.set(sendingAgentId, attempt.clientMessageId);
          localDelivery = onLocalSend({ ...attempt, agentId: sendingAgentId, sentAt, files });
          sendAttemptRef.current = null;
          setValue("");
          setQuote(null);
          setCaret(0);
          clearSubmittedAttachments();
        } else {
          writeSession(session, sendAttemptKey(sendingAgentId), JSON.stringify(attempt));
          markMessageSent(sendingAgentId, sentAt);
        }
      }
      let ok = false;
      if (localDelivery) {
        ok = await localDelivery;
      } else if (fileIds.length > 0 && sendingAgentId != null) {
        try {
          const accepted = await client.submitUploadedFiles(
            sendingAgentId,
            fileIds,
            content,
            attempt.clientMessageId,
            attempt.quote,
          );
          recordBatchAccepted(accepted, content, attempt.quote);
          ok = true;
        } catch (err: unknown) {
          onUploadError?.(errMsg(err));
          ok = false;
        }
      } else {
        ok = await onSend(content, fileIds, attempt.clientMessageId, attempt.quote);
      }
      if (ok) {
        track("composer-send");
        if (accepted?.agentId === sendingAgentId) {
          void client.recordSuggestionFeedback(accepted.agentId, {
            offer_id: accepted.offerId, candidate_index: accepted.index,
            outcome: content === accepted.text ? "accepted" : "edited", sent_text: content,
          }, `feedback:${attempt.clientMessageId}`).catch((error: unknown) => diagnostics.warn(`Suggestion feedback failed: ${errMsg(error)}`));
          if (acceptedCandidate.current === accepted) acceptedCandidate.current = null;
        }
        if (prevAgentIdRef.current === sendingAgentId) {
          if (suggestions) {
            setReplySelection({
              options: suggestions,
              agentId: sendingAgentId,
              index: replyIndex,
              consumed: true,
            });
          }
          if (!optimistic) {
            setValue((current) => (current.trim() === content ? "" : current));
            if (quoteRef.current === sendingQuote) setQuote(null);
            setCaret(0);
            clearSubmittedAttachments();
          }
        }
        if (sendingAgentId != null) {
          if (retainedDraftsRef.current.get(sendingAgentId) === attempt.clientMessageId) {
            retainedDraftsRef.current.delete(sendingAgentId);
          }
          if (!optimistic || readSession(session, draftKey(sendingAgentId))?.trim() === content) {
            removeSession(session, draftKey(sendingAgentId));
          }
          if (sendingQuote && JSON.stringify(readQuote(session, sendingAgentId)) === JSON.stringify(sendingQuote)) {
            removeSession(session, quoteKey(sendingAgentId));
          }
          const persisted = readSendAttempt(session, sendingAgentId);
          if (!optimistic || persisted?.clientMessageId === attempt.clientMessageId) {
            removeSession(session, sendAttemptKey(sendingAgentId));
          }
        }
        if (isAttempt(sendAttemptRef.current, attempt.clientMessageId)) {
          sendAttemptRef.current = null;
        }
      } else if (sendingAgentId != null) {
        if (optimistic) {
          if (content && !readSession(session, draftKey(sendingAgentId))) {
            writeSession(session, draftKey(sendingAgentId), content);
          }
          if (sendingQuote && !readQuote(session, sendingAgentId)) {
            writeSession(session, quoteKey(sendingAgentId), JSON.stringify(sendingQuote));
          }
        } else {
          clearMessageSent(sendingAgentId);
        }
      }
    } catch (error: unknown) {
      if (!(error instanceof MessageDeliveryUnknownError)) {
        if (activeAttempt?.agentId != null) clearMessageSent(activeAttempt.agentId);
        throw error;
      }
    } finally {
      if (!optimistic) {
        sendingRef.current = false;
        setSending(false);
      }
    }
  };

  const submit = () => {
    if (composerLocked || hasPendingStage || deliveryInFlight) return;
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
    if (agentId !== null && suggestionOfferId !== null) acceptedCandidate.current = { agentId, offerId: suggestionOfferId, index: replyIndex, text };
    pendingCaret.current = text.length;
    setCaret(text.length);
    setValue(text);
  };

  const canReceiveFiles = !composerLocked && mode !== "disabled";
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
  const showStop = mode === "busy" && !hasContent && !composerLocked;
  const buttonDisabled =
    composerLocked ||
    mode === "disabled" ||
    (!showStop && (hasPendingStage || deliveryInFlight || !hasContent));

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
          <div className="rounded border border-border bg-muted/40 px-3 py-2 text-sm" data-testid="composer-quote">
            <div className={cn(FLEX, "items-center justify-between gap-2 text-xs text-muted-foreground")}>
              <span>{t("quote")} · {quote.author}</span>
              <button type="button" aria-label={t("removeQuote")} disabled={composerLocked} onClick={clearQuote}>×</button>
            </div>
            <details><summary className="line-clamp-2 whitespace-pre-wrap cursor-pointer">{quote.text}</summary><p className="whitespace-pre-wrap">{quote.text}</p></details>
          </div>
        )}
        <ComposerMetaRow commandHint={commandHint} />
        {filesUploading || deliveryInFlight ? (
          <div
            role="status"
            data-testid="composer-upload-hint"
            className="px-0.5 text-xs leading-4 text-muted-foreground"
          >
            {deliveryInFlight ? t("deliveringUploadsHint") : t("filesUploadingHint")}
          </div>
        ) : null}
        <ComposerHeldBatchBanner
          heldBatch={heldBatch}
          composerLocked={composerLocked}
          onRestore={() =>
            restoreHeldBatch((restoredText, restoredQuote) => {
              if (restoredQuote) {
                setQuote(restoredQuote);
                if (agentId != null) writeSession(session, quoteKey(agentId), JSON.stringify(restoredQuote));
              }
              setValue((cur) => (cur.trim() ? cur : restoredText));
            })
          }
          onRetry={() => void retryHeldBatch()}
        />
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
              aria-label={t("composerInput")}
              aria-description={offeredSuggestion !== null ? t("replySuggestionKeys") : undefined}
              autoComplete="off"
              data-form-type="other"
              data-1p-ignore
              data-lpignore="true"
              placeholder={
                suggestionPlaceholder ??
                (agentTerminated ? t("composerPlaceholderResurrect") : t("composerPlaceholder"))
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
              disabled={mode === "disabled"}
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
                  agentId,
                  mode,
                  coarsePointer,
                  acceptSuggestion,
                  onCycleSuggestion: (nextIndex) => {
                    if (!suggestions) return;
                    setReplySelection({
                      options: suggestions,
                      agentId,
                      index: nextIndex,
                      consumed: false,
                    });
                  },
                  submit,
                })
              }
            />
            <SendButton
              data-testid="composer-send"
              state={sending ? "sending" : showStop ? "stop" : "send"}
              aria-label={sending ? "Sending" : showStop ? "Stop current turn" : "Send message"}
              disabled={buttonDisabled}
              onClick={() => {
                if (showStop) {
                  track("composer-stop");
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
